"""Session routes: CRUD, send, stream, merge/switch, model/prompt/description management."""

import asyncio
import gzip
import hashlib
import json
import logging
import math
import re
import sqlite3
import subprocess
import time
import uuid
from collections import Counter
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Optional, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import (
    BaseModel, ConfigDict, Field, StrictFloat, StrictInt, ValidationError, WrapValidator,
    field_validator, model_validator,
)
from yaml import YAMLError

from app.db import (
    run_write,
    run_session_db,
    get_all_sessions,
    get_logs_forward,
    get_history_logs,
    get_log_context,
    get_log,
    get_logs,
    get_logs_before,
    get_logs_sync,
    get_runtime_handoff,
    get_session as get_session_row,
    get_session_by_name,
    get_session_scopes_by_name,
    parse_log_kinds,
    search_logs,
)
from app.task_refs import task_ref as public_task_ref
from app.auth import is_owner_mode
from app.deps import manager
from app.backend_protocol import CodexWriterConflictError
from app.errtext import err_text
from app.events import MessageProvenance
from app.models import (
    PersistentModeError, require_persistent_worker, validate_effort_override, validate_model_change_effort,
    ensure_dashboard_visible, ensure_spawn_allowed, ensure_hub_worker_allowed, resolve_model, MODELS,
    claude_profile_for_model, enforce_scope_policy, ensure_claude_profile_admitted,
    get_model_spec, scope_gate_kwargs,
)
from app.manager import LifecycleQuarantineError, SpawnConflict
from app.pipeline import SpawnEffortError, get_role, require_high_default
from app.quota_gate import QuotaGateError
from app.routes.errors import keyed_auth_required
from app.routes.tm import GoalFields, _acceptance_actor
from app.session import AgentSession, AgentStatus
from app.session_state import empty_context
from app.status_policy import is_internal_telemetry_status
from app.user_message_display import add_user_message_time_prefix, annotate_user_message
from app.workspace import WorktreeRemovalError, bounded_git_env

logger = logging.getLogger("orchestra.sessions")

router = APIRouter()


@router.get("/api/logs/search")
async def search_logs_endpoint(query: str, scope: str | None = None,
                              all_projects: bool = False, agent: str | None = None,
                              date_from: str | None = None, date_to: str | None = None,
                              limit: int = 20, kinds: str | None = None):
    query = query.strip()
    if not query or len(query) > 200:
        return JSONResponse({"error": "query must contain 1–200 characters"}, status_code=400)
    if all_projects and scope:
        return JSONResponse({"error": "scope cannot be combined with all_projects"}, status_code=400)
    if not all_projects and not scope:
        return JSONResponse({"error": "scope is required unless all_projects=true"}, status_code=400)
    for value in (date_from, date_to):
        if value:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return JSONResponse({"error": "dates must use YYYY-MM-DD"}, status_code=400)
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                return JSONResponse({"error": "dates must use YYYY-MM-DD"}, status_code=400)
    if date_from and date_to and date_from > date_to:
        return JSONResponse({"error": "date_from must be on or before date_to"}, status_code=400)
    if agent is not None and (not agent.strip() or len(agent) > 100):
        return JSONResponse({"error": "agent must contain 1–100 characters"}, status_code=400)
    if agent is not None:
        agent = agent.strip()
    try:
        parse_log_kinds(kinds)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    # The worker owns the SQLite connection for its entire lifetime. AnyIO bounds
    # concurrent workers; cancellation never closes a connection from the loop.
    result = await run_in_threadpool(
        search_logs,
        query, scope=None if all_projects else scope, agent=agent,
        date_from=date_from, date_to=date_to, limit=max(1, min(limit, 50)), kinds=kinds,
    )
    return JSONResponse(result)


@router.get("/api/logs/{log_id}/context")
async def log_context_endpoint(log_id: int, scope: str | None = None,
                              all_projects: bool = False, before: int = 5,
                              after: int = 5):
    if all_projects and scope:
        return JSONResponse({"error": "scope cannot be combined with all_projects"}, status_code=400)
    if not all_projects and not scope:
        return JSONResponse({"error": "scope is required unless all_projects=true"}, status_code=400)
    rows = await run_in_threadpool(
        get_log_context,
        log_id,
        scope=None if all_projects else scope,
        before=max(0, min(before, 10)),
        after=max(0, min(after, 10)),
    )
    if rows is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse([
        {**row, "content": str(row.get("content") or "")[:4000]}
        for row in rows
    ])


def _worker_not_found(name: str, scope: str) -> JSONResponse:
    """Explain whether a name is foreign to this scope or absent everywhere."""
    requested_scope = (scope or "").rstrip("/")
    foreign_scopes = set()
    for session in getattr(manager, "sessions", {}).values():
        if session.name == name and session.scope.rstrip("/") != requested_scope:
            foreign_scopes.add(session.scope)
    for row in get_all_sessions():
        if row["name"] == name and row["scope"].rstrip("/") != requested_scope:
            foreign_scopes.add(row["scope"])

    if foreign_scopes:
        areas = ", ".join(sorted(foreign_scopes))
        return JSONResponse(
            {
                "error": (
                    f"worker '{name}' exists in another scope ({areas}), not in the "
                    f"requested scope; use that scope or call list_agents"
                ),
                "code": "worker_in_other_scope",
                "worker": name,
                "scopes": sorted(foreign_scopes),
            },
            status_code=404,
        )
    return JSONResponse(
        {
            "error": (
                f"worker '{name}' does not exist in any scope; call list_agents "
                "to check available workers"
            ),
            "code": "worker_not_found",
            "worker": name,
        },
        status_code=404,
    )


async def _wait_for_merge_idle(session) -> bool:
    """Wait for an explicit turn-completion signal before changing worker branches."""
    if session.status.value == "idle":
        return True
    if not session.loaded or session.status.value != "running":
        return False
    return await session.wait_for_turn_completion()


def _existing_branch_verdict(worktree_path: str, branch: str, scope: str,
                             force: bool) -> dict:
    """Что делать с УЖЕ существующей целевой веткой при возврате воркера на задачу (#61).

    Три исхода в словаре #17:
    - ветки нет → обычный путь;
    - есть, и наша запись о мерже доказывает, что её содержимое в базе → пересоздать
      от базы (BENIGN): после сквоша слияние базы в такую ветку конфликтует ровно там,
      где база доработала те же строки;
    - есть, запись о мерже указывает ДРУГУЮ голову → после мержа на ветке появилась
      работа, и пересоздание её уничтожит (FATAL), пока человек не скажет force.

    Записи о мерже нет вовсе (ветка старше таблицы или мержилась руками) → прежний путь:
    решать за человека, что его работа не нужна, платформа не вправе.
    """
    from app.db import find_merge_proof
    from app.workspace import _inspect_branch_ref, _resolve_repo, inspect_worktree_identity

    # Политика ДОБАВЛЯЕТ путь, а не отменяет старый: если репозиторий не читается,
    # решение просто не принимается, и всё идёт как раньше — иначе непрочитанный worktree
    # ломал бы любой switch, включая те, что работали годами.
    try:
        repo = _resolve_repo(worktree_path, worktree_path)
    except Exception as e:
        logger.warning("switch verdict skipped for %s: %s: %s",
                       worktree_path, type(e).__name__, e)
        return {"recreate_from_base": False, "discard_current": force}
    # Уйти с ТЕКУЩЕЙ ветки мешает та же слепота: её содержимое тоже слито сквошем, и
    # проверка деревьев считает его неподтверждённым. Та же запись об операции — то же
    # доказательство, и тогда покидать ветку можно без ручного force.
    discard_current = force
    if not discard_current:
        try:
            current_branch, current_head = inspect_worktree_identity(worktree_path)
        except RuntimeError:
            current_branch, current_head = "", ""
        current_proof = find_merge_proof(scope, current_branch) if current_branch else None
        discard_current = bool(current_proof and current_head in current_proof["heads"])

    try:
        head = _inspect_branch_ref(repo, branch)
    except RuntimeError as e:
        logger.warning("switch verdict skipped for %s: %s", branch, e)
        return {"recreate_from_base": False, "discard_current": discard_current}
    if head is None:
        return {"recreate_from_base": False, "discard_current": discard_current}
    if force:
        return {"recreate_from_base": True, "discard_current": True}
    proof = find_merge_proof(scope, branch)
    if not proof:
        return {"recreate_from_base": False, "discard_current": discard_current}
    if head in proof["heads"]:
        return {"recreate_from_base": True, "discard_current": discard_current}
    return {
        "ok": False,
        "state": "branch_has_work_after_merge",
        "error": (
            f"branch '{branch}' has commits made after it was merged (head {head}, "
            f"merged {', '.join(proof['heads'])}, operation {proof['operation_id']}) — "
            f"recreating this target branch from base would discard its commits; "
            "the worker's current branch is unaffected; pass force=true to discard"
        ),
    }


def _session_base_branch(session, requested: str = "") -> str:
    """Resolve an explicit or persisted lifecycle base against the actual repository."""
    from app.workspace import resolve_base_branch

    worktree_path = session.worktree_path
    if not worktree_path:
        raise ValueError("session has no worktree")
    return resolve_base_branch(worktree_path, requested or getattr(session, "base_branch", ""))


def _unlanded_work(session, worktree_path: str) -> dict:
    """Describe worker work that has not reached its base; an empty reason means none."""
    from app.workspace import branch_wip_status, inspect_worktree_identity

    try:
        base = _session_base_branch(session, "")
        wip = branch_wip_status(worktree_path, base_ref=base)
        _branch, head = inspect_worktree_identity(worktree_path)
    except Exception as error:
        return {"reason": f"worker branch state is unknown: {err_text(error)}", "head": ""}
    if wip.get("error"):
        return {"reason": f"worker branch state is unknown: {wip['error']}", "head": head}
    parts = []
    if wip["uncommitted"]:
        parts.append(f"{len(wip['uncommitted'])} uncommitted file(s)")
    if wip["unmerged_commits"]:
        parts.append(f"{len(wip['unmerged_commits'])} commit(s) not in {base}")
    return {"reason": ", ".join(parts), "head": head}


class CreateSessionRequest(GoalFields):
    keep_branch: bool = False
    name: str
    cwd: str
    model: str = "hub-gpt-6.2-sol"
    scope: Optional[str] = None
    system_prompt: str = ""
    use_worktree: bool = False
    repo_path: Optional[str] = None
    is_orchestrator: bool = False
    role: str = ""
    task_id: str = ""
    description: str = ""
    base_branch: str = ""
    parent_name: str = ""
    standalone: bool = False
    effort: Literal["low", "medium", "high", "xhigh", "max", "persistent"] | None = None
    persistent_deadline_seconds: StrictInt | None = None
    mcp_servers: dict = {}
    pipeline: str = ""
    profile: str = ""
    disabled_tools: list[str] = []
    owned_dirs: list[str] = []
    tg_topic: bool = False
    planned_initial_turn: bool = False
    initial_task_title: str = ""
    initial_delivery_id: str = ""
    auto_task_title: str = ""
    auto_task_priority: int = 2
    auto_task_acceptance_command: str = ""
    model_policy_override_reason: str = ""
    model_reason: str = ""
    kesha_worker: bool = False
    template: str = ""

    @field_validator("name")
    @classmethod
    def validate_name(cls, v):
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,49}$", v):
            raise ValueError("name must be alphanumeric with ._- allowed, 1-50 chars")
        return v

    @field_validator("model")
    @classmethod
    def validate_model(cls, v):
        resolved = resolve_model(v)
        if resolved not in MODELS:
            raise ValueError(f"unknown model '{v}'. Available: {', '.join(MODELS.keys())}")
        return resolved

    @field_validator("cwd")
    @classmethod
    def validate_cwd(cls, v):
        if not Path(v).is_dir():
            raise ValueError(f"cwd does not exist: {v}")
        return v

    @field_validator("initial_delivery_id")
    @classmethod
    def validate_initial_delivery_id(cls, value):
        if value:
            try:
                return str(uuid.UUID(value))
            except ValueError as error:
                raise ValueError("initial_delivery_id must be a UUID") from error
        return value

    @model_validator(mode="after")
    def validate_worktree(self):
        if self.use_worktree and not self.repo_path:
            raise ValueError("repo_path required when use_worktree=True")
        if self.is_orchestrator and "model" not in self.model_fields_set:
            try:
                role = get_role(self.pipeline or "default", self.role or "orchestrator")
            except (OSError, YAMLError) as error:
                raise ValueError(str(error)) from error
            if role is not None and role.is_orchestrator:
                self.model = resolve_model(role.model)
        if self.effort == "high" and not self.standalone:
            role_name = self.role or ("orchestrator" if self.is_orchestrator else "worker")
            try:
                active, _, _ = manager._spawn_pipeline(
                    (self.scope or self.cwd).rstrip("/"), self.pipeline, role_name, self.parent_name,
                )
                require_high_default(get_role(active, role_name), self.model)
            except (OSError, YAMLError) as exc:
                raise SpawnEffortError("Cannot verify the pipeline default for high effort") from exc
        elif self.effort not in (None, "persistent"):
            validate_effort_override(self.model, self.effort, standalone=self.standalone)
        return self


class SendRequest(BaseModel):
    chat_id: StrictInt | None = None
    channel: Literal["", "dashboard", "kesha", "kesha_worker", "bridge"] = ""
    message: str
    scope: str
    sender: str | None = None
    wake: bool = True
    delivery_id: str = ""
    # #219 T1b: класс сообщения ребёнка. Необязательное поле с совместимым
    # умолчанием — старые процессы `mcp_stdio.py` живут до реконнекта и его не
    # пошлют (грабля #215/#217). Неизвестное значение → буферизуем (fail-closed).
    message_kind: str | None = None
    interrupt: bool = False
    after_turn: bool = False


class ChecklistUpdateRequest(BaseModel):
    items: list[str]
    completed: list[StrictInt]
    current: StrictInt | None = None
    estimates_minutes: list[StrictFloat | StrictInt | None] | None = None


def _verified_mcp_session(request: Request) -> dict | None:
    from app.mcp_proof import check_mcp_proof

    session_id = request.headers.get("x-orchestra-session-id", "").strip()
    proof = request.headers.get("x-orchestra-mcp-proof", "")
    if not session_id or not check_mcp_proof(session_id, proof):
        return None
    row = get_session_row(session_id)
    if not row or row.get("status") == "archived":
        return None
    return row


def _is_orchestrator_row(row: dict) -> bool:
    return bool(row.get("is_orchestrator")) or row.get("role") in {
        "orchestrator", "sub-orchestrator",
    }


class InitialDeliveryRequest(BaseModel):
    delivery_id: str
    message: str
    scope: str
    sender: str


class SpawnResumeRequest(BaseModel):
    scope: str
    delivery_id: str
    task: str
    template: str = ""


class ScopeRequest(BaseModel):
    scope: str


# Точка на измеренной кривой, а не «разумное значение»: 5 мин снимают 2.06% расхода
# платформы, 30 мин — 4.35%, 60 мин — 4.94% (.orchestra/tasks/231/research.md §3.7).
# Дедлайн покупается задержкой, поэтому вызывающий вправе выбрать свою точку.
DEFAULT_FAN_DEADLINE_SECONDS = 1800.0


class OpenFanRequest(BaseModel):
    fan_id: str
    parent_name: str
    scope: str
    children: list[str]
    deadline_seconds: float | None = None
    reducer: str | None = None

    @field_validator("deadline_seconds")
    @classmethod
    def validate_deadline(cls, v):
        # NaN даёт веер, который не истечёт НИКОГДА: `deadline_at <= ?` для NaN ложно
        # при любом времени. Отрицательный — веер, истёкший до рождения.
        if v is None:
            return v
        if not math.isfinite(v):
            raise ValueError("deadline_seconds must be finite")
        if v < 0 or v > 86400:
            raise ValueError("deadline_seconds must be within [0, 86400]")
        return v


class FanMemberTerminalRequest(BaseModel):
    fan_id: str
    child: str
    state: str
    summary: str = ""


def _conditional(request: Request, payload, cache_control: str = "no-cache", *,
                 max_body_bytes: int | None = None) -> Response:
    """Отдать payload с ETag, а при совпадении If-None-Match — пустой 304.

    Дашборд опрашивает `/api/sessions` каждые 3 секунды, и ответ весит 48.8 КБ даже когда
    ничего не изменилось (замер 21.08) — почти мегабайт в минуту и один из ШЕСТИ браузерных
    слотов, из которых один навсегда занят SSE. Условный запрос убирает тело целиком, пока
    состояние агентов не поменялось; ключ считается от самого ответа, поэтому рассинхрон
    невозможен by design. `no-cache` означает «кешируй, но всегда переспрашивай» — без него
    браузер не пришлёт If-None-Match.
    """
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if max_body_bytes is not None and len(body) > max_body_bytes:
        return Response(status_code=204, headers={"Cache-Control": cache_control})
    # A weak validator covers both HTTP content encodings of the same JSON.
    tag = 'W/"' + hashlib.md5(body).hexdigest() + '"'
    headers = {"ETag": tag, "Cache-Control": cache_control, "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    # Ordinary dashboard browsers advertise bare gzip. Compress here in the DB
    # worker so Starlette does not spend tens of ms deflating history on the loop.
    encodings = request.headers.get("accept-encoding", "").lower().split(",")
    if len(body) >= 1024 and any(value.strip() == "gzip" for value in encodings):
        body = gzip.compress(body, compresslevel=6, mtime=0)
        headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type="application/json", headers=headers)


def _resolve_authorized_scope(
    request: Request | None,
    raw_scope: str | None,
) -> tuple[str, JSONResponse | None]:
    from app.mcp_proof import resolve_and_authorize_scope

    resolved, status_code, error_payload = resolve_and_authorize_scope(request, raw_scope)
    if error_payload is not None:
        return "", JSONResponse(error_payload, status_code=status_code)
    return resolved, None


def _authorized_model_surface(request: Request | None) -> Literal["agents", "dashboard"]:
    """Classify a request after successful _resolve_authorized_scope."""
    from app.mcp_proof import PROOF_HEADER

    # Scope authorization has already verified any non-empty MCP identity headers.
    # Use that result even if the request also has a dashboard cookie.
    if request is not None and (
        request.headers.get("x-orchestra-session-id", "").strip()
        or request.headers.get(PROOF_HEADER, "").strip()
    ):
        return "agents"
    return "dashboard"


@router.get("/api/sessions")
async def list_sessions(request: Request, scope: Optional[str] = None):
    # Resolve authorization, read the listing and encode the resulting response
    # together. A cold SQLite or runtime metadata read must not stall live SSE.
    def snapshot():
        from app.checklists import summaries_for_sessions
        from app.limit_wake import safe_limit_wake_marks

        resolved_scope, error_response = _resolve_authorized_scope(request, scope)
        if error_response is not None:
            return error_response
        rows = manager.list_sessions(resolved_scope or None)
        summaries = summaries_for_sessions(rows)
        marks = safe_limit_wake_marks()
        for row in rows:
            if row.get("id") in summaries:
                row["checklist_progress"] = summaries[row["id"]]
            if row.get("id") in marks:
                row["limit_wake"] = marks[row["id"]]
        return _conditional(request, rows)

    return await asyncio.to_thread(snapshot)


@router.get("/api/sessions/{name}/info-panel")
async def get_info_panel(name: str, scope: str):
    from app import checklists

    target = get_session_by_name(name, scope)
    if not target:
        return JSONResponse({"error": f"session '{name}' not found"}, status_code=404)
    is_orchestrator = _is_orchestrator_row(target)
    live = manager.sessions.get(target["id"])
    live_status = getattr(live, "status", target.get("status", "idle"))
    payload = {
        "session": {
            "id": target["id"], "name": name, "is_orchestrator": is_orchestrator,
            "status": getattr(live_status, "value", live_status),
            "model": live.model if live else target.get("model", ""),
            "task_id": live.task_id if live else target.get("task_id", ""),
        },
        "checklist": checklists.get_checklist(target["id"], target.get("task_id") or ""),
        "children": [],
    }
    if is_orchestrator:
        rows = await asyncio.to_thread(manager.list_sessions, scope)
        for row in rows:
            if row["id"] == target["id"]:
                continue
            if row.get("parent_id") != target["id"] and row.get("parent_name") != name:
                continue
            if row.get("status") not in ("running", "waiting"):
                continue
            row["checklist"] = checklists.get_checklist(
                row["id"], row.get("task_id") or "",
            )
            payload["children"].append(row)
    return payload


@router.post("/api/sessions/{name}/checklist")
async def update_session_checklist(name: str, req: ChecklistUpdateRequest, request: Request):
    from app import checklists

    actor = _verified_mcp_session(request)
    if actor is None:
        return JSONResponse({"error": "A valid Orchestra MCP session proof is required."}, status_code=403)
    if actor["name"] != name:
        return JSONResponse({"error": "A session may update only its own checklist."}, status_code=403)
    if _is_orchestrator_row(actor):
        return JSONResponse({"error": "Task checklists are available to worker sessions."}, status_code=403)
    session = manager.sessions.get(actor["id"])
    if session is None or not session.loaded or session.status != AgentStatus.RUNNING:
        return JSONResponse({"error": "The worker must be in an active turn to update its checklist."}, status_code=409)
    turn_key = session._checklist_turn_key or checklists.make_turn_key(session.id, session._turn_gen)
    try:
        result = await asyncio.to_thread(
            checklists.save_checklist,
            session.id,
            session.task_id or "",
            turn_key,
            items=req.items,
            completed=req.completed,
            current=req.current,
            estimates_minutes=req.estimates_minutes,
            model=str(getattr(session, "model", "") or ""),
        )
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=422)
    session._checklist_turn_key = turn_key
    session._checklist_activity_event.set()
    session._log(
        "checklist_update",
        f"Checklist updated: {result['completed']} of {result['total']} steps complete",
        event_id=turn_key,
    )
    return {"ok": True, **result}


def _validate_create_body(value, handler):
    """Return 400 for a manifest mismatch and retain normal 422s for malformed bodies."""
    try:
        return handler(value)
    except ValidationError as exc:
        for error in exc.errors(include_input=False):
            cause = error.get("ctx", {}).get("error")
            if isinstance(cause, SpawnEffortError):
                raise HTTPException(status_code=400, detail=str(cause)) from exc
        raise


@router.post("/api/sessions", status_code=201)
async def create_session(req: Annotated[CreateSessionRequest, WrapValidator(_validate_create_body)],
                         request: Request = None):
    if _workflow(request):
        from app.routes.workflows import spawn
        return await spawn(req, request, _create_session)
    return await _create_session(req, request)


def _workflow(request):
    run = getattr(getattr(request, "state", None), "workflow_run", None)
    return run if isinstance(run, dict) else None


def _wrong_workflow_target(request, session_id):
    return _workflow(request) and session_id != request.state.workflow_worker["session_id"]


async def _create_session(req: CreateSessionRequest, request: Request = None):
    from app.routes.system import _is_safe_path
    if (req.task_id or "").strip() and (req.auto_task_title or "").strip():
        return JSONResponse(
            {"error": "task_id and auto_task_title are mutually exclusive", "code": "invalid_argument"},
            status_code=400,
        )
    if not (0 <= req.auto_task_priority <= 3):
        return JSONResponse(
            {"error": "auto_task_priority must be between 0 and 3", "code": "invalid_argument"},
            status_code=400,
        )
    if not _is_safe_path(req.cwd):
        return JSONResponse({"error": f"cwd not in allowed paths: {req.cwd}"}, status_code=403)
    scope = req.scope or req.cwd

    resolved_template = None
    rendered_initial_message = ""
    effective_description = req.description
    effective_owned_dirs = req.owned_dirs
    effective_accept_criterion = req.accept_criterion
    template_ref = (req.template or "").strip()
    if template_ref:
        from app import initial_deliveries, worker_templates
        from app.prompting import is_orchestrator_role

        eff_role = req.role or ("orchestrator" if req.is_orchestrator else "worker")
        eff_pipeline = req.pipeline or (
            manager._resolve_pipeline(req.parent_name, scope) if req.parent_name else ""
        ) or "default"
        try:
            eff_is_orch = bool(req.is_orchestrator) or manager._role_is_orchestrator(eff_pipeline, eff_role)
        except Exception:
            eff_is_orch = bool(req.is_orchestrator) or is_orchestrator_role(eff_role)

        # If a cut-off retry arrives after the template was edited/broken/removed, detect
        # the matching spawn_intent before failing with a generic 400 so the caller gets
        # an explicit 409 TEMPLATE_CHANGED instead of opaque retry errors (R3 Defect 5).
        def _resolve_and_render_template():
            tpl, tpl_scope = worker_templates.resolve_template_for_request(
                request,
                template_ref,
                raw_scope=scope,
                target_role=eff_role,
                target_is_orchestrator=eff_is_orch,
                pipeline=eff_pipeline,
            )
            rendered = worker_templates.render_template_message(tpl, req.initial_task_title)
            return tpl, tpl_scope, rendered

        try:
            resolved_template, scope, rendered_initial_message = await asyncio.to_thread(
                _resolve_and_render_template
            )
        except worker_templates.WorkerTemplateError as exc:
            if (
                req.initial_delivery_id
                and not isinstance(
                    exc,
                    (worker_templates.TemplateAccessDeniedError, worker_templates.TemplateChangedError),
                )
            ):
                existing = get_session_by_name(req.name, scope)
                if existing:
                    intent = initial_deliveries.get_spawn_intent(str(existing.get("id") or ""))
                    if intent.get("delivery_id") == req.initial_delivery_id and intent.get("template_id"):
                        return JSONResponse(
                            {
                                "error": {
                                    "code": "TEMPLATE_CHANGED",
                                    "message": (
                                        f"template '{intent['template_id']}' changed or became incompatible "
                                        f"since spawn creation: {exc}"
                                    ),
                                },
                                "code": "TEMPLATE_CHANGED",
                            },
                            status_code=409,
                        )
            return JSONResponse(
                {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                status_code=exc.status_code,
            )

        if not effective_description.strip() and resolved_template.description:
            effective_description = resolved_template.description
        if "owned_dirs" not in req.model_fields_set and resolved_template.owned_dirs:
            effective_owned_dirs = list(resolved_template.owned_dirs)
        if resolved_template.accept_criterion.strip() and _workflow(request):
            code = "workflow_template_accept_criterion_forbidden"
            msg = (
                f"workflow children cannot use template '{resolved_template.id}' because it declares "
                "accept_criterion (workflow children do not support task goal/acceptance fields)"
            )
            return JSONResponse({"error": {"code": code, "message": msg}, "code": code}, status_code=403)
        if not effective_accept_criterion.strip() and resolved_template.accept_criterion:
            effective_accept_criterion = resolved_template.accept_criterion

    auto_acceptance_command = (req.auto_task_acceptance_command or "").strip()
    goal = req.goal_fields()
    if not goal.get("accept_criterion") and effective_accept_criterion.strip():
        goal["accept_criterion"] = effective_accept_criterion.strip()
    if goal and (req.task_id or not req.use_worktree):
        return JSONResponse({"error": "a goal requires a new worktree task"}, status_code=400)
    if goal and request is None:
        return JSONResponse({"error": "acceptance requires a caller identity"}, status_code=403)
    if (auto_acceptance_command or goal) and request is not None:
        from app.mcp_proof import caller_may_use_orchestrator_privilege
        if not caller_may_use_orchestrator_privilege(request):
            return JSONResponse(
                {"error": "auto_task_acceptance_command is orchestrator-only"},
                status_code=403,
            )
    run = _workflow(request)
    create_kwargs: dict[str, Any] = {}
    if goal:
        try:
            actor, caller_scope = _acceptance_actor(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        if caller_scope.rstrip("/") != scope.rstrip("/"):
            return JSONResponse({"error": "goal outside the caller's scope"}, status_code=403)
        create_kwargs.update(goal, acceptance_actor=actor)
    if claude_profile_for_model(req.model) is not None:
        scope, error_response = await asyncio.to_thread(_resolve_authorized_scope, request, scope)
        if error_response is not None:
            return error_response
        create_kwargs["claude_profile_surface"] = "agents" if run else _authorized_model_surface(request)
    try:
        if run:
            create_kwargs["parent_id"] = run["parent_session_id"]
        if req.standalone:
            create_kwargs["standalone"] = True
        if req.effort is not None:
            create_kwargs["effort_override"] = req.effort
        if req.persistent_deadline_seconds is not None:
            create_kwargs["persistent_deadline_seconds"] = req.persistent_deadline_seconds
        if req.initial_delivery_id:
            create_kwargs["initial_delivery_id"] = req.initial_delivery_id
        if req.auto_task_title.strip():
            create_kwargs["auto_task_title"] = req.auto_task_title.strip()
        if req.auto_task_priority != 2:
            create_kwargs["auto_task_priority"] = req.auto_task_priority
        if auto_acceptance_command:
            create_kwargs["auto_task_acceptance_command"] = auto_acceptance_command
        session = await manager.create_session(
            name=req.name,
            scope=scope,
            cwd=req.cwd,
            model=req.model,
            system_prompt=req.system_prompt,
            use_worktree=req.use_worktree,
            repo_path=req.repo_path,
            is_orchestrator=req.is_orchestrator,
            role=req.role,
            task_id=req.task_id,
            description=effective_description,
            base_branch=req.base_branch,
            parent_name=req.parent_name,
            **create_kwargs,
            mcp_servers=req.mcp_servers,
            disabled_tools=req.disabled_tools,
            pipeline=req.pipeline,
            profile=req.profile,
            owned_dirs=effective_owned_dirs,
            tg_topic=req.tg_topic,
            planned_initial_turn=req.planned_initial_turn,
            initial_task_title=req.initial_task_title,
            model_policy_override_reason=req.model_policy_override_reason,
            model_reason=req.model_reason,
        )
        if run:
            from app.workflow_runs import register
            register(run, session, req)
        if req.initial_delivery_id:
            from app import initial_deliveries
            initial_deliveries.record_spawn_intent(
                session.id,
                req.initial_delivery_id,
                req.initial_task_title,
                template_id=resolved_template.id if resolved_template is not None else "",
                template_sha8=resolved_template.sha8 if resolved_template is not None else "",
            )
        if getattr(session, "tg_topic", 0):
            topic_updater = getattr(manager, "tg_topic_updater", None)
            if topic_updater:
                await topic_updater(session.name)
        if req.kesha_worker:
            from app.db import kv_set as _kv_set
            _kv_set(f"kesha_notify:{session.id}", "1")
        d = session.to_dict()
        if resolved_template is not None:
            d["template"] = {
                "id": resolved_template.id,
                "sha8": resolved_template.sha8,
                "tier": resolved_template.tier,
            }
            d["rendered_initial_message"] = rendered_initial_message
        if req.initial_task_title:
            from app.models import recommend_task_route
            d["route_recommendation"] = recommend_task_route(
                req.initial_task_title, req.role, req.model, model_reason=req.model_reason, scope=scope,
            )
        if session.task_id:
            from app import tm as _tm
            with _tm._conn() as connection:
                project = _tm.get_project_by_scope(connection, scope)
                task_row = (
                    _tm.resolve_task_ref(connection, session.task_id, project["id"])
                    if project else None
                )
            if task_row:
                d["task"] = _tm.task_dto(
                    task_row,
                    auto_created=bool(getattr(session, "_auto_created_task", False)),
                )
        if req.use_worktree:
            d["repo_path"] = session._spawn_repo_path
            d["git_common_dir"] = session._spawn_git_common_dir
        if session._spawn_warning:
            d["spawn_warning"] = session._spawn_warning
        return d
    except SpawnEffortError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except PersistentModeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status_code)
    except SpawnConflict as conflict:
        return JSONResponse({"error": str(conflict), "code": conflict.result["code"],
                             "result": conflict.result}, status_code=409)
    except QuotaGateError as e:
        return JSONResponse(e.envelope(), status_code=e.status_code)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except sqlite3.IntegrityError:
        return JSONResponse({"error": f"session '{req.name}' already exists"}, status_code=409)
    except Exception as e:
        from app.tm import TaskCreateRequestError
        if isinstance(e, TaskCreateRequestError):
            return JSONResponse(
                {"error": str(e), "reason": e.reason, "request_key": e.request_key},
                status_code=409,
            )
        import traceback
        logger.error(f"spawn failed: {traceback.format_exc()}")
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/sessions/{name}/spawn-resume")
async def spawn_resume(name: str, req: SpawnResumeRequest, request: Request = None):
    """Verdict for a spawn retried after the create call was cut off (V-695)."""
    found = manager.get_by_name(name, req.scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    from app import initial_deliveries
    info = found.to_dict() if found.loaded else dict(found.db_row)
    sid = str(info.get("id") or "")
    template_ref = (req.template or "").strip()
    resolved_template = None
    rendered_initial_message = ""
    if template_ref:
        from app import worker_templates

        intent = initial_deliveries.get_spawn_intent(sid)
        try:
            resolved_template, _tpl_scope = await asyncio.to_thread(
                worker_templates.resolve_template_for_request,
                request,
                template_ref,
                raw_scope=req.scope,
                target_role=str(info.get("role") or "worker"),
                target_is_orchestrator=_is_orchestrator_row(info),
                pipeline=str(info.get("pipeline") or "default"),
            )
        except worker_templates.TemplateChangedError as exc:
            return JSONResponse(
                {"error": {"code": "TEMPLATE_CHANGED", "message": str(exc)}, "code": "TEMPLATE_CHANGED"},
                status_code=409,
            )
        except worker_templates.TemplateAccessDeniedError as exc:
            return JSONResponse(
                {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                status_code=exc.status_code,
            )
        except worker_templates.WorkerTemplateError as exc:
            if intent.get("delivery_id") == req.delivery_id and intent.get("template_id"):
                return JSONResponse(
                    {
                        "error": {
                            "code": "TEMPLATE_CHANGED",
                            "message": (
                                f"template '{intent['template_id']}' changed or was removed "
                                f"since spawn creation: {exc}"
                            ),
                        },
                        "code": "TEMPLATE_CHANGED",
                    },
                    status_code=409,
                )
            return JSONResponse(
                {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                status_code=exc.status_code,
            )

    verdict = initial_deliveries.spawn_resume_verdict(
        sid, req.delivery_id, req.task, req.scope,
        status=str(info.get("status") or ""),
        total_turns=int(info.get("total_turns") or 0),
        template_id=resolved_template.id if resolved_template is not None else "",
        template_sha8=resolved_template.sha8 if resolved_template is not None else "",
    )
    if verdict is not None:
        return JSONResponse({"error": verdict, "code": verdict.get("code")}, status_code=409)
    if resolved_template is not None:
        from app import worker_templates

        try:
            rendered_initial_message = worker_templates.render_template_message(
                resolved_template, req.task
            )
        except worker_templates.WorkerTemplateError as exc:
            return JSONResponse(
                {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                status_code=exc.status_code,
            )
    worktree_path = str(info.get("worktree_path") or "")
    common = ""
    if worktree_path:
        try:
            out = (await asyncio.to_thread(
                subprocess.run,
                ["git", "-C", worktree_path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                env=bounded_git_env(worktree_path), capture_output=True, text=True, timeout=10, check=True,
            )).stdout.strip()
            common = str(Path(out).resolve())
        except (OSError, subprocess.SubprocessError, WorktreeRemovalError):
            pass
    res: dict[str, Any] = {
        "worktree_path": worktree_path,
        "branch": str(info.get("branch") or ""),
        "repo_path": str(Path(common).parent) if common else "",
        "git_common_dir": common,
    }
    if resolved_template is not None:
        res["template"] = {
            "id": resolved_template.id,
            "sha8": resolved_template.sha8,
            "tier": resolved_template.tier,
        }
        res["rendered_initial_message"] = rendered_initial_message
    if info.get("task_id"):
        from app import tm as _tm
        res["task_id"] = str(info["task_id"])
        with _tm._conn() as connection:
            project = _tm.get_project_by_scope(connection, req.scope)
            task_row = (
                _tm.resolve_task_ref(connection, str(info["task_id"]), project["id"])
                if project else None
            )
        if task_row:
            res["task"] = _tm.task_dto(task_row)
    return res


@router.get("/api/sessions/{name}")
async def get_session(name: str, scope: str, request: Request = None, include_usage: bool = False):
    resolved_scope, error_response = await asyncio.to_thread(
        _resolve_authorized_scope, request, scope,
    )
    if error_response is not None:
        return error_response
    found = manager.get_by_name(name, resolved_scope)
    if _wrong_workflow_target(request, found.id if found else None):
        return JSONResponse({"error": "workflow target changed"}, status_code=403)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    # detached: raw DB row keeps legacy response shape (richer than to_dict)
    info = found.to_dict() if found.loaded else dict(found.db_row)
    from app.work_review import assignment
    if assignment(resolved_scope, str(info.get("id") or ""), str(info.get("task_id") or "")) is not None:
        info["work_review_version"] = 3
    if include_usage:
        from app.usage_analytics import session_usage

        info["normalized_usage"] = await asyncio.to_thread(session_usage, found.id, resolved_scope)
    return info


@router.post("/api/sessions/{name}/initial-deliveries", status_code=202)
async def accept_initial_delivery(name: str, req: InitialDeliveryRequest, request: Request = None):
    found = manager.get_by_name(name, req.scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)

    from app import initial_deliveries
    from app.antigravity_acp import is_consumer_model
    run = _workflow(request)
    if _wrong_workflow_target(request, found.id):
        return JSONResponse({"error": "workflow target changed"}, status_code=403)
    if is_consumer_model(found.model) and not found.is_orchestrator:
        from app.mcp_proof import check_mcp_proof
        source_id = request.headers.get("x-orchestra-session-id", "") if request is not None else ""
        proof = request.headers.get("x-orchestra-mcp-proof", "") if request is not None else ""
        if run:
            source_id = run["parent_session_id"]
        source = get_session_row(source_id) if source_id else None
        target = get_session_row(found.id)
        direct_parent = bool(target and source and (
            source["id"] == target.get("parent_id") if target.get("parent_id")
            else source["name"] == target.get("parent_name")))
        if not (direct_parent and source.get("is_orchestrator") and source.get("status") not in {"archived", "closed"}
                and source["scope"] == req.scope and source["name"] == req.sender
                and (run or check_mcp_proof(source_id, proof))):
            return JSONResponse({"error": "antigravity_parent_assignment_proof_required"}, status_code=403)

    try:
        quota_wait = await _preflight_or_quota_wait(found.id)
        provenance = MessageProvenance(
            origin="agent", senders=(req.sender,), subtype="initial_delivery",
            ref=req.delivery_id,
        )
        resource, status_code = await initial_deliveries.accept_initial_delivery(
            delivery_id=req.delivery_id,
            session_id=found.id,
            worker_name=found.name,
            scope=req.scope,
            sender=req.sender,
            message=req.message,
            provenance=provenance,
            quota_wait=quota_wait,
        )
    except sqlite3.DatabaseError:
        if initial_deliveries.get_initial_delivery(req.delivery_id, req.scope) is None:
            return JSONResponse(
                {
                    "error": {
                        "code": "DELIVERY_ACCEPT_REJECTED",
                        "message": "delivery acceptance was not committed; retry is safe",
                        "outcome_unknown": False,
                        "retryable": True,
                        "details": {"commit_state": "NOT_COMMITTED"},
                    }
                },
                status_code=503,
            )
        raise
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(resource, status_code=status_code)


@router.get("/api/initial-deliveries/{delivery_id}")
async def get_initial_delivery(delivery_id: str, scope: str):
    from app import initial_deliveries

    try:
        resource = initial_deliveries.get_initial_delivery(delivery_id, scope)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if resource is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return resource


@router.get("/api/sessions/{name}/prompt")
async def get_session_prompt(name: str, scope: str):
    from app.prompting import read_prompt as _read_prompt
    found = manager.get_by_name(name, scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    sp = found.system_prompt or ""
    is_orch = found.is_orchestrator or False
    base = _read_prompt("base.md")
    base_len = len(base)
    role = ""
    custom = ""
    rest = sp[base_len:].lstrip("\n") if sp[:base_len] == base else sp
    if not is_orch:
        marker = "- Branch: "
        idx = rest.rfind(marker)
        if idx != -1:
            after_marker = rest.find("\n", idx)
            if after_marker != -1:
                role = rest[:after_marker + 1].strip()
                custom = rest[after_marker + 1:].strip()
            else:
                role = rest.strip()
        else:
            role = rest.strip()
    else:
        role = rest.strip()
    return {"system_prompt": sp, "base": base, "role": role, "custom": custom}


_SOURCE_BLOCKS = [
    ("file",   "base",   "Platform Base",       "prompts/base.md",                     "<platform>",         "</background-jobs>", 1),
    ("file",   "role",   "Role",                "prompts/roles/*.md",                  "<role>",             "</role>",            1),
    ("module", "module", "Safety & Conduct",    "prompts/modules/safety.md",           "<safety>",           "</safety>",          1),
    ("module", "module", "Engineering & Git",   "prompts/modules/code-quality.md",     "<code-quality>",     "</code-quality>",    1),
    ("module", "module", "Model Routing",       "prompts/modules/model-routing.md",    "<model-routing>",    "</model-routing>",   1),
    ("module", "module", "Orchestration",       "prompts/modules/orchestration.md",    "<orchestration>",    "</orchestration>",   1),
    ("module", "module", "Worker Lifecycle",    "prompts/modules/worker-lifecycle.md", "<worker-lifecycle>", "</worker-lifecycle>",1),
    ("module", "module", "Report Format",       "prompts/modules/report-format.md",    "<report-format>",    "</report-format>",   1),
    ("module", "module", "Knowledge Base",      "prompts/modules/knowledge.md",        "<knowledge>",        "</knowledge>",       1),
    ("dynamic","dynamic","Identity",            "manager.py",                          "<identity>",         "</identity>",        1),
]


def _parse_prompt_blocks(text: str) -> list[dict]:
    """Split system prompt into blocks by SOURCE (files/modules/dynamic), not XML tags."""
    import re
    blocks = []
    consumed = set()

    for btype, tag, title, source, open_tag, close_tag, nth in _SOURCE_BLOCKS:
        start = -1
        pos = 0
        for _ in range(nth):
            idx = text.find(open_tag, pos)
            if idx == -1:
                break
            start = idx
            pos = idx + len(open_tag)
        if start == -1:
            continue
        end = text.find(close_tag, start + len(open_tag))
        if end == -1:
            continue
        end += len(close_tag)
        content = text[start:end].strip()
        if title == "Role":
            role_match = re.search(r'## Role:\s*(.+)', content)
            if role_match:
                title = f"Role: {role_match.group(1).strip()}"
        blocks.append({
            "type": btype, "tag": tag, "title": title,
            "source": source, "size": len(content), "content": content,
            "_start": start, "_end": end,
        })
        consumed.update(range(start, end))

    tail = []
    pos = 0
    for b in sorted(blocks, key=lambda x: x["_start"]):
        gap = text[pos:b["_start"]].strip()
        if gap:
            tail.append(gap)
        pos = b["_end"]
    remaining = text[pos:].strip()
    if remaining:
        tail.append(remaining)
    tail_text = "\n\n".join(tail)

    if tail_text:
        sections = re.split(r'(?=^## )', tail_text, flags=re.MULTILINE)
        for sec in sections:
            sec = sec.strip()
            if not sec:
                continue
            heading = sec.split('\n')[0].strip('#').strip()[:80] or "Text"
            blocks.append({
                "type": "dynamic", "tag": "dynamic", "title": heading,
                "source": "manager.py", "size": len(sec), "content": sec,
                "_start": 999999,
            })

    blocks.sort(key=lambda x: x.get("_start", 999999))
    for b in blocks:
        b.pop("_start", None)
        b.pop("_end", None)
    return blocks


@router.get("/api/sessions/{name}/prompt-blocks")
async def get_prompt_blocks(name: str, scope: str):
    found = manager.get_by_name(name, scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    sp = found.system_prompt or ""
    if not sp.strip():
        return []
    return _parse_prompt_blocks(sp)


@router.get("/api/sessions/{name}/context")
async def get_session_context(name: str, scope: str):
    found = manager.get_by_name(name, scope)
    if not found:
        return empty_context()
    if not found.loaded:
        context = found._last_context
        max_tokens = context.get("max_tokens")
        if type(max_tokens) is not int or max_tokens <= 0:
            try:
                max_tokens = get_model_spec(found.model).context_length
            except ValueError:
                max_tokens = 0
        return {
            "percentage": context.get("percentage", 0),
            "total_tokens": context.get("total_tokens", 0),
            "max_tokens": max_tokens,
            **{key: context[key] for key in ("known", "cache_hit", "cache_hit_accuracy") if key in context},
        }
    return await found.get_context()


SSE_HEARTBEAT_SECONDS = 15


@router.get("/api/sessions/{name}/stream")
async def stream_session_logs(name: str, scope: str, request: Request, after_id: int = 0, limit: int = 500):
    limit = min(limit, 1000)
    import json
    session_id = await run_session_db(manager.get_session_id, name, scope)
    if _wrong_workflow_target(request, session_id):
        return JSONResponse({"error": "workflow target changed"}, status_code=403)
    if not session_id:
        return JSONResponse({"error": "not found"}, status_code=404)
    stored = await run_session_db(get_session_row, session_id)

    def with_status(payload: dict) -> dict:
        # Живую сессию перерешаем на КАЖДОМ событии: на коннекте её может не быть в
        # реестре (idle-воркер не загружен), а через минуту её грузит `ensure_loaded`
        # и она идёт ход по ЭТОМУ же стриму. Клиент верит `agent_status` каждого
        # события, поэтому статус, замороженный на коннекте, затирал бы верный.
        live_session = manager.get(session_id)
        status = (
            live_session.status.value
            if live_session is not None
            else str((stored or {}).get("status") or "idle")
        )
        result = annotate_user_message({**payload, "agent_status": status})
        if payload.get("type") in {"text", "thinking"} and str(payload.get("event_id", "")).startswith("acp:"):
            result["item_id"] = payload["event_id"]
        # Compaction keeps a Codex turn "running" for minutes; the chat names it and the
        # Stop button asks before cutting it (02.11).
        compaction = getattr(live_session, "compaction_state", None)
        if callable(compaction):
            compaction = compaction()
            result["compaction"] = compaction if isinstance(compaction, dict) else None
        if payload.get("type") == "__session" and isinstance(live_session, AgentSession):
            result["pending_tool_wait"] = live_session._turns.pending_tool_wait
            result["server_time"] = time.time()
        if payload.get("type") == "status":
            result["status_hidden"] = is_internal_telemetry_status(
                str(payload.get("content") or "")
            )
        return result

    async def event_generator():
        from app.live_broker import STREAM_CLOSE, broker, coalesce
        run = _workflow(request)
        delivery_id = request.query_params.get("delivery_id") if run else None
        previous = None
        last_id = after_id
        loop = asyncio.get_running_loop()
        last_emission = loop.time()

        def frame(payload):
            nonlocal last_emission
            last_emission = loop.time()
            return f"data: {json.dumps(payload)}\n\n"

        q = broker.subscribe(session_id)  # session_id == manager.get_session_id == session.id
        try:
            # Первым делом называем сессию, которую мы разрешили из name+scope. Клиент
            # держит историю по session_id и до этого события знает её лишь по своей карте,
            # которая могла устареть (агента убили и подняли под тем же именем). Правду
            # знает только сервер, и он обязан сказать её ДО первой строки истории.
            identity = {"type": "__session", "session_id": session_id}
            initial = with_status(identity)
            last_wait = initial.get("pending_tool_wait")
            yield frame(initial)
            # initial history first (one-shot) — preserves load-more behavior
            owner_mode = is_owner_mode()

            def _hidden_for_client(entry: dict) -> bool:
                if owner_mode:
                    return False
                t = entry.get("type")
                if t in {"thinking", "thinking_stream"}:
                    return True
                if t in {"subagent_stream", "subagent_event"} and entry.get("event_type") in {"thinking", "thinking_stream"}:
                    return True
                return False

            if after_id == 0:
                for log in await run_session_db(get_logs_before, session_id, before_id=2**31 - 1, limit=limit):
                    last_id = log["id"]
                    if _hidden_for_client(log):
                        continue
                    yield frame(with_status(log))
            while True:
                if await request.is_disconnected():
                    return
                # Tool boundaries and submissions can be silent in the log.
                # Reuse the handshake on changes only, never cache wait state in history.
                live = manager.get(session_id)
                wait = live._turns.pending_tool_wait if isinstance(live, AgentSession) else None
                if wait != last_wait:
                    last_wait = wait
                    yield frame(with_status({**identity, "pending_tool_wait": wait, "server_time": time.time()}))
                # 1) drain live partials FIRST (ephemeral, no id) — they always
                #    precede their final 'text' row, so emit before polling DB.
                batch = []
                closing = False
                while len(batch) < 500:  # cap per tick — don't starve disconnect check
                    try:
                        payload = q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if payload is STREAM_CLOSE:
                        closing = True
                        break
                    batch.append(payload)
                drained = len(batch)
                for payload in coalesce(batch):
                    if _hidden_for_client(payload):
                        continue
                    yield frame(with_status(payload))
                if closing:
                    return
                # 2) DB-persisted logs (finals + all other log types)
                # Capture before yielding to the reader. A concurrent commit or
                # overflow must survive this read, even if the queue ends empty.
                generation = q.dirty_generation
                q.changed.clear()
                logs = await run_session_db(get_logs_forward, session_id, after_id=last_id, limit=5000)
                for log in logs:
                    last_id = log["id"]
                    if _hidden_for_client(log):
                        continue
                    yield frame(with_status(log))
                if run:
                    from app.routes.workflows import receipt
                    from app.workflow_runs import active
                    try:
                        await run_session_db(active, run["run_id"])
                        if delivery_id:
                            if not previous or previous["delivery_state"] != "SUBMITTED":
                                payload = await run_session_db(receipt, run, delivery_id, session_id)
                            else:
                                payload = previous
                            state = with_status({"type": "__delivery", "delivery_state": payload["delivery_state"],
                                                 "user_log_id": payload["user_log_id"]})
                            if state != previous:
                                yield frame(state)
                                previous = state
                    except (ValueError, KeyError, OSError):
                        return
                remaining = SSE_HEARTBEAT_SECONDS - (loop.time() - last_emission)
                if remaining <= 0:
                    yield frame({"type": "__heartbeat"})
                    remaining = SSE_HEARTBEAT_SECONDS
                if generation != q.dirty_generation or not q.empty() or len(logs) == 5000:
                    continue
                # Keep a bounded fallback poll for writers outside AgentSession.
                try:
                    async with asyncio.timeout(min(remaining, 0.1 if logs or drained else 0.5)):
                        await q.changed.wait()
                except TimeoutError:
                    pass
        finally:
            broker.unsubscribe(session_id, q)
    return StreamingResponse(event_generator(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Only these plain call/result pairs are unconditionally folded by both chat modes.
# Unknown/wrapped tools, inter-agent deliveries, orphan results and media keep the
# normal representation. Projection is used only for the initial detached snapshot.
_HISTORY_DETAIL_TOOLS = frozenset({
    "bash", "exec_command", "shell", "run_command", "read", "read_file", "view_file",
    "edit", "edit_file", "write", "write_file", "grep", "glob", "apply_patch",
    "functions.exec_command", "functions.apply_patch", "functions.write_stdin",
})

_HISTORY_EDIT_BODIES = {"new_string", "old_string", "content", "Content"}
_HISTORY_MEDIA = re.compile(r"""['"]?(?:data|type)['"]?\s*[:=]\s*['"](?:image['"]|[A-Za-z0-9+/=\s]{500})""")


def _compact_chat_tools(rows: list[dict]) -> None:
    for row in rows:
        if row["type"] != "thinking":
            continue
        content = row["content"] or ""
        prefix = content[:256]
        # The folded reasoning preview strips Markdown then shows 92 UTF-16
        # units. Enough plain characters before any code fence fixes that
        # preview independently of the tail. ACP segments use a separate card.
        segment = row.get("item_id") or row.get("event_id") or ""
        if (len(content) > 1024 and not segment.startswith("acp:")
                and "`" not in prefix and sum(char.isalnum() for char in prefix) > 92
                and not _HISTORY_MEDIA.search(content)):
            row["content"] = prefix
            row["history_deferred"] = True

    uses = Counter(row.get("tool_use_id") for row in rows)
    for call, result in zip(rows, rows[1:]):
        if call["type"] != "tool" or result["type"] != "tool_result":
            continue
        call_id = call.get("tool_use_id")
        if not call_id or call_id != result.get("tool_use_id") or uses[call_id] != 2:
            continue
        name, sep, body = (call["content"] or "").partition(":")
        tool = (call.get("tool_name") or name).lower()
        if tool not in _HISTORY_DETAIL_TOOLS or name.strip().lower() != tool:
            continue
        if result.get("tool_name") and result["tool_name"].lower() != tool:
            continue
        if sep and len(body) > 512 and not (call.get("projection") or call.get("trunc")):
            # The normal card consumes the canonical row on expansion. Its folded
            # title needs command/description/path, but never an edit's source text.
            if isinstance(call.get("raw_input"), dict):
                del call["raw_input"]
                call["history_deferred"] = True
            if tool in {"edit", "edit_file", "write", "write_file"}:
                try:
                    parsed = json.loads(body)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.keys() & _HISTORY_EDIT_BODIES:
                    for field in _HISTORY_EDIT_BODIES:
                        parsed.pop(field, None)
                    call["content"] = name + ": " + json.dumps(
                        parsed, ensure_ascii=False, separators=(",", ":"),
                    )
                    call["history_deferred"] = True
        content = result["content"] or ""
        if (len(content) > 512 and not result.get("projection")
                and not _HISTORY_MEDIA.search(content)
                and "<tool_use_error>" not in content):
            result["content"] = content[:128]
            result["history_deferred"] = True


class ReadAckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str = Field(min_length=1)
    last_seen_log_id: StrictInt = Field(gt=0, le=2**63 - 1)
    session_id: str | None = Field(default=None, min_length=1)


@router.post("/api/sessions/{name}/read-ack")
async def acknowledge_session_read(name: str, request: Request):
    from app import db, tg_read_sync
    from app.auth import require_operator_csrf

    if not tg_read_sync.enabled():
        return {"ok": True}
    if not is_owner_mode() or "authorization" in request.headers:
        return JSONResponse({"error": "owner dashboard required"}, status_code=403)
    await asyncio.to_thread(require_operator_csrf, request)
    try:
        ack = ReadAckRequest.model_validate(await request.json())
    except ValueError:
        return JSONResponse({"error": "invalid read acknowledgement"}, status_code=422)

    def resolve():
        scope, error = _resolve_authorized_scope(request, ack.scope)
        if error is not None:
            return None, None, error
        if not scope:
            return None, None, JSONResponse({"error": "scope required"}, status_code=422)
        session_id = manager.get_session_id(name, scope)
        if not session_id or (ack.session_id is not None and ack.session_id != session_id):
            return None, None, JSONResponse({"error": "session not found"}, status_code=404)
        with db._conn() as conn:
            belongs = conn.execute(
                """SELECT 1 FROM logs JOIN sessions ON sessions.id = logs.session_id
                   WHERE logs.id = ? AND sessions.id = ? AND sessions.scope = ?
                     AND sessions.name = ? AND sessions.status != 'archived'""",
                (ack.last_seen_log_id, session_id, scope, name),
            ).fetchone()
        if not belongs:
            return None, None, JSONResponse({"error": "log not found in session"}, status_code=404)
        try:
            topic = tg_read_sync._registry().primary_topic(name)
        except ImportError:
            topic = None
        return session_id, topic, None

    session_id, topic, error = await asyncio.to_thread(resolve)
    if error is not None:
        return error
    if topic is not None:
        tg_read_sync.submit(session_id, name, *topic, ack.last_seen_log_id)
    return {"ok": True}


_CHAT_PREFETCH_MAX_BYTES = 256 * 1024
_CHAT_PREFETCH_TAIL_LIMIT = 100
_CHAT_PREFETCH_FORWARD_LIMIT = 33


def _read_chat_prefetch(session_id: str, after_id: int, limit: int | None,
                        *, forward: bool) -> list[dict] | None:
    from app.db import _conn

    max_rows = _CHAT_PREFETCH_FORWARD_LIMIT if forward else _CHAT_PREFETCH_TAIL_LIMIT
    page_limit = max_rows if limit is None else min(limit, max_rows)
    if forward:
        page = "WHERE session_id = ? AND id > ? ORDER BY id ASC LIMIT ?"
        params = (session_id, after_id, page_limit)
    else:
        page = "WHERE session_id = ? ORDER BY id DESC LIMIT ?"
        params = (session_id, page_limit)

    # On modern SQLite, octet_length reads the size of TEXT from record metadata.
    # Unprojected content is a lower bound. JSON escaping, annotations and other
    # fields are accounted for when encoding the response.
    size = "octet_length(content)" if sqlite3.sqlite_version_info >= (3, 43) else "length(content)"
    with _conn() as conn:
        conn.execute("BEGIN")
        content_bytes = conn.execute(
            f"SELECT COALESCE(SUM(size), 0) FROM (SELECT {size} AS size FROM logs {page})",
            params,
        ).fetchone()[0]
        if content_bytes > _CHAT_PREFETCH_MAX_BYTES:
            return None
        if forward:
            return get_logs_forward(session_id, after_id, page_limit, conn=conn)
        return get_logs(session_id, limit=page_limit, conn=conn)


@router.get("/api/sessions/{name}/logs")
async def get_session_logs(name: str, request: Request, scope: str,
                           after_id: int = 0, before_id: int = 0,
                           limit: int | None = None, max_bytes: int = 0, cap: int = 0,
                           compact_tools: bool = False):
    # Live chat snapshots are authoritative state, not an asset. A browser/intermediary
    # replaying an older 200 here recreates the exact "old messages, then SSE catches up"
    # staircase that the network-first client is designed to eliminate.
    if limit is not None:
        limit = max(0, min(limit, 1000))
    elif before_id > 0:
        limit = 500

    def snapshot():
        resolved_scope, error_response = _resolve_authorized_scope(request, scope)
        if error_response is not None:
            return error_response
        session_id = manager.get_session_id(name, resolved_scope)
        if _wrong_workflow_target(request, session_id):
            return JSONResponse({"error": "workflow target changed"}, status_code=403)
        if not session_id:
            return JSONResponse({"error": "not found"}, status_code=404)
        prefetch = request.headers.get("x-orchestra-chat-prefetch") == "1"

        def annotate(log: dict) -> dict:
            result = annotate_user_message(log)
            if result.get("type") != "status":
                return result
            return {
                **result,
                "status_hidden": is_internal_telemetry_status(
                    str(log.get("content") or "")
                ),
            }

        if before_id > 0:
            page_limit = min(limit, _CHAT_PREFETCH_TAIL_LIMIT) if prefetch else limit
            byte_budget = max(0, min(max_bytes, 1 << 20))
            logs = get_logs_before(session_id, before_id, page_limit,
                                   0 if prefetch else byte_budget,
                                   max(0, min(cap, 1 << 20)))
            if prefetch and byte_budget and sum(
                len((log.get("content") or "").encode()) for log in logs
            ) > byte_budget:
                return Response(status_code=204, headers={"Cache-Control": "no-store"})
        elif prefetch:
            forward = after_id > 0 or (after_id == 0 and "after_id" in request.query_params)
            logs = _read_chat_prefetch(session_id, after_id, limit, forward=forward)
            if logs is None:
                return Response(status_code=204, headers={"Cache-Control": "no-store"})
        elif after_id > 0:
            if limit is None:
                logs = get_logs(session_id, after_id=after_id)
            else:
                logs = get_logs(session_id, after_id=after_id, limit=limit)
        elif limit is None:
            logs = get_logs(session_id, after_id=after_id)
        else:
            logs = get_logs(session_id, limit=limit)
        if compact_tools and before_id > 0:
            _compact_chat_tools(logs)
        payload = [annotate(log) for log in logs]
        return _conditional(
            request, payload, cache_control="no-store",
            max_body_bytes=_CHAT_PREFETCH_MAX_BYTES if prefetch else None,
        )

    return await asyncio.to_thread(snapshot)


@router.get("/api/logs/sync")
async def logs_sync(after_id: int = 0, tail: int = 20, cap: int = 16384):
    """Зеркало журнала для браузера: все сессии всех проектов одним ответом.

    Scope не принимает намеренно — пользователь один, а логи ключуются по session_id.
    ``tail=0`` — карта сессий без строк журнала; дашборд ходит именно так с #72, потому
    что предзагрузка на все сессии стоила 145 КБ по проводу, а рисовалось из неё ~5%.
    Инкремент (after_id > 0) tail игнорирует и весит единицы КБ.
    """
    return get_logs_sync(after_id=max(after_id, 0),
                         tail=max(0, min(tail, 200)),
                         cap=max(256, min(cap, 1 << 20)))


@router.get("/api/logs/{log_id}/locate")
async def locate_log(log_id: str, request: Request):
    """Resolve a dashboard fragment without fetching message bodies or session prompts."""
    from app import db

    # AuthMiddleware handles the dashboard login. This cross-project lookup
    # isn't an internal-token, agent or workflow capability.
    if ("authorization" in request.headers or _workflow(request) is not None
            or _authorized_model_surface(request) != "dashboard"):
        return JSONResponse({"error": "dashboard required"}, status_code=403)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", log_id) or int(log_id) > 2**63 - 1:
        return JSONResponse({"error": "invalid log id"}, status_code=422)

    def lookup():
        with db._conn() as conn:
            return conn.execute(
                """SELECT logs.session_id, sessions.name, sessions.scope
                   FROM logs JOIN sessions ON sessions.id = logs.session_id
                   WHERE logs.id = ? AND sessions.status != 'archived'""",
                (int(log_id),),
            ).fetchone()

    row = await asyncio.to_thread(lookup)
    headers = {"Cache-Control": "no-store"}
    if not row:
        return JSONResponse({"error": "not found"}, status_code=404, headers=headers)
    return JSONResponse(dict(row), headers=headers)


@router.get("/api/logs/{log_id}")
async def get_single_log(log_id: int, request: Request):
    """Одна строка журнала целиком — для кнопки «загрузить целиком» под обрезанной (#74).

    Объявлен ПОСЛЕ /api/logs/sync намеренно: маршруты разбираются по порядку, и путь
    ``sync`` должен достаться своему обработчику, а не свалиться сюда с 422.
    """
    def full_row():
        row = get_log(log_id)
        if not row:
            return JSONResponse({"error": "not found"}, status_code=404)
        return _conditional(request, annotate_user_message(row), cache_control="no-store")

    return await asyncio.to_thread(full_row)


@router.post("/api/fan/open")
async def open_fan(req: OpenFanRequest):
    """#231 T1: единственный вход в барьер #219 — до этого `open_fan()` не звал никто.

    Родитель объявляет веер сразу после спавна детей: пока веер открыт, их отчёты
    копятся, и родитель просыпается один раз вместо N. Замер выгоды и кривая по
    дедлайну — `.orchestra/tasks/231/research.md` §3.7.
    """
    from app import fan_barrier
    deadline = (
        req.deadline_seconds
        if req.deadline_seconds is not None
        else DEFAULT_FAN_DEADLINE_SECONDS
    )
    fan_barrier.open_fan(
        fan_id=req.fan_id,
        parent_name=req.parent_name,
        scope=req.scope,
        children=req.children,
        deadline_seconds=deadline,
        reducer=req.reducer or "",
    )
    fan_barrier.schedule_deadline(req.fan_id)
    return {"ok": True, "fan_id": req.fan_id, "children": len(req.children)}


@router.post("/api/fan/member/terminal")
async def mark_fan_member_terminal(req: FanMemberTerminalRequest):
    from app import fan_barrier

    released = fan_barrier.record_terminal(
        req.child,
        req.state,
        summary=req.summary,
        fan_id=req.fan_id,
    )
    if released:
        target = fan_barrier.parent_of(req.fan_id)
        if target:
            recipient = fan_barrier.reducer_of(req.fan_id) or target[0]
            destination = await manager.ensure_loaded(recipient, target[1])
            if destination is not None:
                provenance = MessageProvenance(
                    origin="platform", senders=("Orchestra",),
                    subtype="fan_manifest", ref=req.fan_id,
                )
                await manager.send(
                    destination.id, fan_barrier.manifest_text(req.fan_id),
                    provenance=provenance,
                )
    return {"ok": True, "fan_id": req.fan_id, "released": released}


async def _preflight_or_quota_wait(session_id: str):
    """Гейт квот закрыт → не отказ, а решение для приёмки в `WAITING_QUOTA` (V-678).

    Любая другая ошибка предполётной проверки по-прежнему отказывает приёмку.
    """
    try:
        await manager.preflight_message_delivery(session_id)
    except QuotaGateError as error:
        return error.decision
    return None


@asynccontextmanager
async def _keyed_delivery_preflight(session_id: str):
    lock = manager.get_session_lock(session_id)
    if lock.locked():
        target = manager.sessions.get(session_id)
        if target is not None and target.accepts_delivery_during_acp_submission():
            # The runner can hold this lock while ACP waits for the caller's slot.
            # Receipt acceptance is synchronous through the SQLite commit.
            yield None
            return
    async with lock:
        yield await _preflight_or_quota_wait(session_id)


async def _enqueue_for_busy_session(target, name, req, provenance):
    from app import mailbox

    queue_id = await run_write(
        mailbox.enqueue, recipient=name, scope=req.scope, sender=req.sender or "",
        body=req.message, provenance=provenance,
    )
    if target.status == AgentStatus.IDLE and not target._turns.mailbox_held_by_stop():
        target._spawn_bg(target._turns._deliver_mailbox_when_free())
    return queue_id


def _extract_kesha_reply_chat_id(message: str) -> str | None:
    # Consume one horizontal separator. Any extra spaces are handled by split().
    header = re.match(r"^\[KESHA_HANDOFF[^\S\r\n]([^\[\]\r\n]+)\]", message.lstrip())
    if not header:
        return None
    chat_id = None
    for token in header.group(1).split():
        key, sep, value = token.partition("=")
        if not sep or not key:  # Reject a split value such as reply_chat_id=111 222.
            return None
        if key == "reply_chat_id":
            if chat_id is not None or not re.fullmatch(r"-?\d{1,20}", value):
                return None
            chat_id = value
    return chat_id


def _with_reply_hint(name: str, message: str) -> str:
    if "reply_kesha.py" in message:
        return message
    return _render_reply_hint(name, message, _extract_kesha_reply_chat_id(message))


def _render_reply_hint(name: str, message: str, chat_id: str | None, delivery_id: str = "") -> str:
    chat_arg = f" --chat-id {chat_id}" if chat_id is not None else ""
    correlation = f" --handoff-id {delivery_id}" if delivery_id else ""
    routing = (f"Сохрани привязку ответа{correlation}{chat_arg}. " if delivery_id else
               "(При необходимости явного адресата можно добавить --to <alias|id|all>.) ")
    _orchestra_root = Path(__file__).resolve().parents[2]
    _reply_hint = (
        "\n\n[Инструкция ответа Кеше: автопуш ходов для оркестраторов отключён. "
        "Когда будет готов итоговый результат именно по ЭТОМУ запросу Кеши, "
        "отправь Кеше СТРОГО ОДИН финальный ответ командой:\n"
        f"{_orchestra_root / '.venv/bin/python'} {_orchestra_root / 'scripts/reply_kesha.py'} "
        f"--sender {name}{chat_arg} --message \"<итоговый ответ>\"{correlation}\n"
        f"{routing}"
        "НЕ отправляй в Кешу промежуточные статусы («запустил воркера») и ответы "
        "на личные сообщения владельца из TG-топиков.]"
    )
    return message + _reply_hint


def _direct_loopback(request: Request) -> bool:
    host = (getattr(getattr(request, "client", None), "host", "") or "").strip()
    return (
        host in {"127.0.0.1", "::1", "localhost"}
        and not any(header in request.headers for header in (
            "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
        ))
    )


def _keyed_handoff(request: Request | None) -> str:
    """Only explicit bridge headers can authenticate a receipt without MCP."""
    from app.auth import check_internal_token

    if (request is None or not _direct_loopback(request)
            or request.headers.get("x-orchestra-session-id")
            or request.headers.get("x-orchestra-mcp-proof")
            or not check_internal_token(request.headers.get("authorization", ""))):
        return ""
    if request.headers.get("x-orchestra-kesha-worker", "").strip() == "1":
        return "kesha_worker"
    if request.headers.get("x-orchestra-kesha-handoff", "").strip() == "1":
        return "kesha_handoff"
    return ""


async def _send_unkeyed(target, message, *, provenance, message_kind=None):
    """Keep the legacy response while a durable runner owns slow live steers."""
    from app import message_deliveries
    from app.restart_drain import _session_generation

    if getattr(target, "is_busy", False) is True:
        if target.needs_switch:
            # Busy workers cannot switch. Preserve lifecycle quarantine errors.
            await manager._auto_switch_before_delivery(target)
        if target.is_busy:
            if manager.sessions.get(target.id) is not target:
                raise KeyError(f"session not found: {target.id}")
            target.preflight_live_steer()
            # The runner rechecks the captured generation under the target lock.
            resource, status = await message_deliveries.accept_message_delivery(
                delivery_id=str(uuid.uuid4()), source_principal="http:unkeyed",
                source_scope=target.scope, target_session_id=target.id,
                target_name=target.name, target_scope=target.scope,
                target_task_id=target.task_id or "", target_generation=_session_generation(target),
                message=message, rendered_message=message, message_kind=message_kind,
                provenance=provenance,
            )
            if status != 202:
                raise RuntimeError(resource["error"]["message"])
            await message_deliveries.allow_immediate_dispatch(target.id)
            return
    return await manager.send(
        target.id, message, provenance=provenance,
        **({"message_kind": message_kind} if message_kind else {}),
    )


@router.post("/api/sessions/{name}/send")
async def send_message(name: str, req: SendRequest, request: Request = None):
    try:
        if req.message_kind == "kesha_reply_ack":
            from app import message_deliveries

            if _keyed_handoff(request) != "kesha_handoff" or req.sender or req.message:
                return JSONResponse({"error": "internal handoff ack required"}, status_code=403)
            if not await run_session_db(
                message_deliveries.acknowledge_handoff, req.delivery_id, req.chat_id, name,
            ):
                return JSONResponse({"error": "handoff binding mismatch"}, status_code=409)
            return {"ok": True}

        # Normalize before receipt hashing so retries via either spelling agree.
        if req.interrupt and not req.message_kind:
            req = req.model_copy(update={"message_kind": "urgent"})
        if req.delivery_id.strip():
            from app import fan_barrier

            # Keyed sends carry only direct messages, escalations and urgent steers.
            if (not req.wake or req.after_turn or (
                    req.message_kind is not None
                    and not fan_barrier.is_turn_end_bypass_kind(req.message_kind))):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": {
                            "code": "UNSUPPORTED_KEYED_INGRESS",
                            "message": "keyed receipts support waking direct messages only",
                            "outcome_unknown": False,
                        },
                    },
                    status_code=400,
                )
            from app.mcp_proof import check_mcp_proof
            from app.auth import is_auth_enabled, validate_session
            import os

            source_id = (request.headers.get("x-orchestra-session-id", "")
                         if request is not None else "").strip()
            run = _workflow(request)
            if run:
                source_id = run["parent_session_id"]
            proof = (request.headers.get("x-orchestra-mcp-proof", "")
                     if request is not None else "")
            source = await run_in_threadpool(get_session_row, source_id) if source_id else None
            operator = bool(
                request is not None
                and validate_session(request.cookies.get("session", ""))
            )
            if not run and not operator and request is not None and not is_auth_enabled():
                _client_host = (getattr(getattr(request, "client", None), "host", "") or "").strip()
                _is_local_browser = (
                    _client_host in {"127.0.0.1", "::1", "localhost"}
                    and not request.headers.get("x-forwarded-for")
                    and not request.headers.get("x-real-ip")
                    and not request.headers.get("authorization")
                    and not request.headers.get("x-orchestra-session-id")
                )
                if _is_local_browser:
                    from urllib.parse import urlparse
                    _sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                    _origin_ref = (request.headers.get("origin") or request.headers.get("referer") or "").strip()
                    _origin_host = (urlparse(_origin_ref).hostname or "").lower() if _origin_ref else ""
                    if _sec_site == "same-origin" or _origin_host in {"127.0.0.1", "localhost", "::1"}:
                        operator = True
            handoff = _keyed_handoff(request) if not run and not operator else ""
            if operator:
                source_id = ""
                source = None
            elif handoff:
                if req.sender is not None:
                    return keyed_auth_required()
            elif not source or not (run or check_mcp_proof(source_id, proof)):
                return keyed_auth_required(
                    "keyed delivery requires a valid MCP proof", include_ok=True,
                )
            if source and req.sender is not None and req.sender != source["name"]:
                return keyed_auth_required()
            if source and req.scope != source["scope"]:
                return keyed_auth_required()
            source_is_orchestrator = bool(
                source and (
                    source.get("is_orchestrator")
                    or source.get("role") in {"orchestrator", "sub-orchestrator"}
                )
            )
            from app import message_deliveries

            try:
                delivery_id = message_deliveries._validate_id(req.delivery_id)
            except ValueError as error:
                return JSONResponse(
                    {
                        "error": {
                            "code": "INVALID_DELIVERY_ID",
                            "message": str(error),
                            "outcome_unknown": False,
                        }
                    },
                    status_code=400,
                )
            source_principal = (
                f"operator:{os.environ.get('DASHBOARD_USER', '')}"
                if operator else f"mcp:{source_id}"
            )
            if run:
                source_principal = f"workflow:{run['run_id']}"
            source_name = source["name"] if source else ""
            source_scope = source["scope"] if source else req.scope
            source_task_id = (source.get("task_id") or "") if source else ""
            reply_chat_id = None
            if handoff:
                source_principal = f"internal:{handoff}"
                if handoff == "kesha_handoff":
                    raw_chat = _extract_kesha_reply_chat_id(req.message)
                    if raw_chat and raw_chat.isascii() and 0 < int(raw_chat) < 2**63:
                        reply_chat_id = int(raw_chat)
                    rendered = _render_reply_hint(
                        name, req.message, str(reply_chat_id) if reply_chat_id else None,
                        delivery_id if reply_chat_id else "",
                    )
                else:
                    rendered = _with_reply_hint(name, req.message)
                provenance = MessageProvenance("user", ("kesha",), handoff, delivery_id)
            else:
                rendered = req.message if operator else f"[from:{source_name}] {req.message}"
                provenance = MessageProvenance(
                    origin="user" if operator else "agent",
                    senders=("user" if operator else source_name,),
                    subtype="direct_message", ref=delivery_id,
                )
            if operator or handoff:
                from app.owner_activity import note_owner_activity

                note_owner_activity("dashboard_send")

            existing = await run_in_threadpool(message_deliveries._row, delivery_id)
            if existing is not None:
                if handoff:
                    if existing["source_principal"] != source_principal:
                        return keyed_auth_required()
                    # The receipt hashes the rendered hint too. Keep retries stable across hint changes.
                    if existing["message"] == req.message:
                        rendered = existing["rendered_message"]
                elif not operator and existing["source_session_id"] != source_id:
                    return keyed_auth_required()
                if name != existing["target_name"]:
                    conflict, conflict_status = message_deliveries._conflict(delivery_id)
                    return JSONResponse(conflict, status_code=conflict_status)
                if (existing["state"] == "FAILED_BEFORE_SUBMIT"
                        and existing["source_principal"] != message_deliveries.HANDOFF_PRINCIPAL):
                    async with _keyed_delivery_preflight(existing["target_session_id"]) as quota_wait:
                        resource, status_code = (
                            await message_deliveries.accept_message_delivery(
                                delivery_id=delivery_id,
                                source_session_id=source_id or None,
                                source_principal=source_principal,
                                source_name=source_name,
                                source_scope=source_scope,
                                source_task_id=source_task_id,
                                target_session_id=existing["target_session_id"],
                                target_name=existing["target_name"],
                                target_scope=existing["target_scope"],
                                target_task_id=existing["target_task_id"],
                                target_generation=existing["target_generation"],
                                message=req.message,
                                rendered_message=rendered,
                                message_kind=req.message_kind,
                                wake=req.wake,
                                provenance=provenance,
                                quota_wait=quota_wait,
                            )
                        )
                else:
                    resource, status_code = await message_deliveries.accept_message_delivery(
                        delivery_id=delivery_id,
                        source_session_id=source_id or None,
                        source_principal=source_principal,
                        source_name=source_name,
                        source_scope=source_scope,
                        source_task_id=source_task_id,
                        target_session_id=existing["target_session_id"],
                        target_name=existing["target_name"],
                        target_scope=existing["target_scope"],
                        target_task_id=existing["target_task_id"],
                        target_generation=existing["target_generation"],
                        message=req.message,
                        rendered_message=rendered,
                        message_kind=req.message_kind,
                        wake=req.wake,
                        provenance=provenance,
                    )
                return JSONResponse(resource, status_code=status_code)

            # Use one indexed snapshot for both local and cross-project resolution.
            known_targets = await run_in_threadpool(get_session_scopes_by_name, name)
            exact_archived = any(
                row["scope"].rstrip("/") == req.scope.rstrip("/")
                and row["status"] == "archived"
                for row in known_targets
            )
            exact_active = any(
                row["scope"].rstrip("/") == req.scope.rstrip("/")
                and row["status"] != "archived"
                for row in known_targets
            )
            target = manager.get_by_name(name, req.scope) if exact_active else None
            if _wrong_workflow_target(request, target.id if target else None):
                return JSONResponse({"error": "workflow target changed"}, status_code=403)
            if target is None:
                candidates = [row for row in known_targets if row["status"] != "archived"]
                if exact_archived or not candidates:
                    return JSONResponse(
                        {
                            "error": {
                                "code": "TARGET_NOT_FOUND",
                                "message": f"agent '{name}' not found",
                                "outcome_unknown": False,
                            }
                        },
                        status_code=404,
                    )
                if not source_is_orchestrator and not operator and not handoff:
                    return keyed_auth_required(
                        "cross-project target requires an orchestrator proof",
                    )
                if len(candidates) != 1:
                    return JSONResponse(
                        {
                            "error": {
                                "code": "TARGET_NAME_AMBIGUOUS",
                                "message": f"target name '{name}' is ambiguous across projects",
                                "outcome_unknown": False,
                            }
                        },
                        status_code=409,
                    )
                target = manager.get_by_name(name, candidates[0]["scope"])
            if target is None:
                return JSONResponse(
                    {
                        "error": {
                            "code": "TARGET_NOT_FOUND",
                            "message": f"agent '{name}' not found",
                            "outcome_unknown": False,
                        }
                    },
                    status_code=404,
                )
            if handoff == "kesha_handoff" and not target.is_orchestrator:
                return keyed_auth_required("handoff requires an orchestrator target")
            async with _keyed_delivery_preflight(target.id) as quota_wait:
                target_generation = (
                    f"session={target.id}|task={getattr(target, 'task_id', '')}|"
                    f"branch={getattr(target, 'branch', '')}|"
                    f"needs_switch={int(bool(getattr(target, 'needs_switch', False)))}"
                )
                resource, status_code = await message_deliveries.accept_message_delivery(
                    delivery_id=delivery_id,
                    source_session_id=source_id or None,
                    source_principal=source_principal,
                    source_name=source_name,
                    source_scope=source_scope,
                    source_task_id=source_task_id,
                    target_session_id=target.id,
                    target_name=target.name,
                    target_scope=target.scope,
                    target_task_id=getattr(target, "task_id", "") or "",
                    target_generation=target_generation,
                    message=req.message,
                    rendered_message=rendered,
                    message_kind=req.message_kind,
                    wake=req.wake,
                    provenance=provenance,
                    quota_wait=quota_wait,
                    reply_chat_id=reply_chat_id,
                    notify_worker=handoff == "kesha_worker" and not target.is_orchestrator,
                )
            return JSONResponse(resource, status_code=status_code)
        if request is not None:
            from app.mcp_proof import check_mcp_proof

            source_id = request.headers.get("x-orchestra-session-id", "").strip()
            source = get_session_row(source_id) if source_id else None
            authenticated_sender = bool(
                source and check_mcp_proof(
                    source_id, request.headers.get("x-orchestra-mcp-proof", "")
                )
            )
            if authenticated_sender:
                if source["scope"] != req.scope or (
                    req.sender and req.sender != source["name"]
                ):
                    return keyed_auth_required(
                        "sender and scope must match the authenticated MCP session"
                    )
                req = req.model_copy(update={"sender": source["name"]})
            elif req.sender:
                return keyed_auth_required(
                    "sender is derived from a valid MCP proof, not the request body"
                )
        if req.sender:
            provenance = MessageProvenance(
                origin="agent", senders=(req.sender,), subtype="http_send",
            )
        else:
            from app.auth import check_internal_token, is_auth_enabled, validate_session

            # Человеком считается ТОЛЬКО предъявивший валидную куку. Прежнее
            # `not is_auth_enabled() or ...` превращало любого безымянного вызывающего в
            # человека на контуре без `DASHBOARD_USER` — а это штатный путь из README.
            # Признак «мы не проверяем, кто пришёл» не равен признаку «пришёл владелец»;
            # происхождение это утверждение об АВТОРСТВЕ, и на таком контуре оно было
            # ложным. Вызов при этом не отвергается: ветка `origin="unknown"` ниже уже
            # написана, доставка идёт, теряется только чужая личность.
            operator = bool(
                request is not None
                and validate_session(request.cookies.get("session", ""))
            )
            if not operator and request is not None and not is_auth_enabled():
                _client_host = (getattr(getattr(request, "client", None), "host", "") or "").strip()
                _is_local_browser = (
                    _client_host in {"127.0.0.1", "::1", "localhost"}
                    and not request.headers.get("x-forwarded-for")
                    and not request.headers.get("x-real-ip")
                    and not request.headers.get("authorization")
                    and not request.headers.get("x-orchestra-session-id")
                )
                if _is_local_browser:
                    from urllib.parse import urlparse
                    _sec_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                    _origin_ref = (request.headers.get("origin") or request.headers.get("referer") or "").strip()
                    _origin_host = (urlparse(_origin_ref).hostname or "").lower() if _origin_ref else ""
                    if _sec_site == "same-origin" or _origin_host in {"127.0.0.1", "localhost", "::1"}:
                        operator = True
            kesha_handoff = False
            bridge_handoff = False
            if not operator and request is not None:
                _is_loopback = _direct_loopback(request)
                _is_kesha_worker = (
                    req.channel == "kesha_worker"
                    or request.headers.get("x-orchestra-kesha-worker", "").strip() == "1"
                )
                _has_kesha_signal = (
                    req.channel in {"kesha", "kesha_worker"}
                    or request.headers.get("x-orchestra-kesha-handoff", "").strip() == "1"
                    or _is_kesha_worker
                    or req.message.lstrip().startswith("[от Кеши]")
                    or req.message.lstrip().startswith("[KESHA_HANDOFF")
                )
                _has_bridge_signal = (
                    not _has_kesha_signal
                    and not request.headers.get("x-orchestra-session-id")
                    and (
                        req.channel == "bridge"
                        or request.headers.get("x-orchestra-bridge", "").strip() == "1"
                    )
                )
                if _is_loopback and (_has_kesha_signal or _has_bridge_signal) and check_internal_token(
                    request.headers.get("authorization", "")
                ):
                    _live = getattr(manager, "sessions", None) or {}
                    _live_target = next(
                        (
                            x for x in _live.values()
                            if getattr(x, "name", None) == name
                            and (not req.scope or getattr(x, "scope", None) == req.scope)
                        ),
                        None,
                    )
                    if _live_target is None and req.scope:
                        _live_by_name = [
                            x for x in _live.values()
                            if getattr(x, "name", None) == name
                        ]
                        if len(_live_by_name) == 1:
                            _live_target = _live_by_name[0]
                    _row_target = (
                        await asyncio.to_thread(get_session_by_name, name, req.scope)
                        if req.scope else None
                    )
                    if _row_target is None:
                        _all_rows = await asyncio.to_thread(get_all_sessions)
                        _matches = [
                            r for r in _all_rows
                            if r.get("name") == name
                            and r.get("status") != "archived"
                            and (not req.scope or r.get("scope") == req.scope)
                        ]
                        if not _matches and req.scope:
                            _matches = [
                                r for r in _all_rows
                                if r.get("name") == name and r.get("status") != "archived"
                            ]
                        if len(_matches) == 1:
                            _row_target = _matches[0]
                    _target_is_orch = bool(
                        (_live_target is not None and (
                            getattr(_live_target, "is_orchestrator", False)
                            or getattr(_live_target, "role", "") in {"orchestrator", "sub-orchestrator"}
                        ))
                        or (_row_target is not None and (
                            _row_target.get("is_orchestrator")
                            or _row_target.get("role") in {"orchestrator", "sub-orchestrator"}
                        ))
                    )
                    if _has_kesha_signal:
                        kesha_handoff = _target_is_orch or _is_kesha_worker
                    elif _has_bridge_signal:
                        bridge_handoff = _target_is_orch
            if kesha_handoff:
                _target_sid = getattr(_live_target, "id", None) or (_row_target.get("id") if _row_target else None)
                if _target_sid and _is_kesha_worker and not _target_is_orch:
                    from app.db import kv_set as _kv_set
                    await asyncio.to_thread(_kv_set, f"kesha_notify:{_target_sid}", "1")
                req = req.model_copy(update={"message": _with_reply_hint(name, req.message)})
                provenance = MessageProvenance(
                    origin="user",
                    senders=("kesha",),
                    subtype="kesha_worker" if _is_kesha_worker else "kesha_handoff",
                )
            elif bridge_handoff:
                provenance = MessageProvenance(
                    origin="user",
                    senders=("bridge",),
                    subtype="bridge",
                )
            else:
                provenance = MessageProvenance(
                    origin="user" if operator else "unknown",
                    senders=("user",) if operator else (("dashboard",) if req.channel == "dashboard" else ("unknown",)),
                    subtype="dashboard" if req.channel == "dashboard" else "http_send",
                )
        if provenance.origin == "user":
            from app.owner_activity import note_owner_activity

            note_owner_activity("dashboard_send")
        from app.antigravity_acp import ensure_interactive_input
        if req.after_turn and req.channel == "dashboard":
            # The second dashboard mode queues only an active turn.  An idle target
            # follows the existing immediate path below, so this flag never changes
            # ordinary delivery semantics.
            live = getattr(manager, "sessions", None) or {}
            target = next(
                (x for x in live.values()
                 if getattr(x, "name", None) == name
                 and getattr(x, "scope", None) == req.scope),
                None,
            )
            busy = target is not None and str(
                getattr(getattr(target, "status", ""), "value", getattr(target, "status", ""))
            ) in {"running", "waiting"}
            if busy:
                try:
                    ensure_interactive_input(getattr(target, "model", ""), provenance, target_session=target)
                except ValueError as error:
                    return JSONResponse({"error": str(error), "queued": False}, status_code=403)
                queue_id = await _enqueue_for_busy_session(target, name, req, provenance)
                return {
                    "ok": True,
                    "queued": True,
                    "queue_id": queue_id,
                    "message": req.message,
                }
        # A non-waking delivery must not load or activate the recipient.  The
        # requested scope is the mailbox address supplied by the sender.
        if not req.wake:
            # #231, находка ревью реализации (F3, раунд 2): ящик разгружается в КОНЦЕ
            # хода. У получателя, который прямо сейчас не работает, следующего конца
            # хода может не быть НИКОГДА — и `wake=False` его не создаёт по построению.
            # Поэтому экономия применяется только там, где она вообще возможна: к
            # получателю, про которого мы ЗНАЕМ, что он занят и ход у него кончится.
            # Во всех остальных случаях (не знаем, не загружен, простаивает) — обычная
            # доставка. Корректность дороже экономии; замер §3.6 и берётся с занятых.
            # Оракул на «неизвестный → в ящик» перезаморожен и снят: он предписывал
            # тихую потерю (F3 ревью реализации).
            live = getattr(manager, "sessions", None) or {}
            target = next(
                (x for x in live.values()
                 if getattr(x, "name", None) == name
                 and getattr(x, "scope", None) == req.scope),
                None,
            )
            busy = target is not None and str(
                getattr(getattr(target, "status", ""), "value", getattr(target, "status", ""))
            ) in {"running", "waiting"}
            if busy:
                durable_target = await asyncio.to_thread(
                    get_session_by_name, name, req.scope,
                )
                taskless_assignment = bool(
                    req.sender and durable_target and not durable_target.get("task_id")
                )
                if not taskless_assignment:
                    try:
                        ensure_interactive_input(getattr(target, "model", ""), provenance, target_session=target)
                    except ValueError as error:
                        return JSONResponse({"error": str(error), "queued": False}, status_code=403)
                    await _enqueue_for_busy_session(target, name, req, provenance)
                    return {"ok": True, "queued": True}
            # известно, что получатель простаивает → будим, иначе сообщение залежится
        session = await manager.ensure_loaded(name, req.scope)
        if not session:
            session = await manager.ensure_loaded_any(name)
        if not session:
            all_names = [s.name for s in manager.sessions.values()]
            for row in get_all_sessions():
                if row["name"] not in all_names:
                    all_names.append(row["name"])
            similar = [n for n in all_names if name.lower() in n.lower() or n.lower() in name.lower()]
            hint = f" Similar: {', '.join(similar[:5])}" if similar else f" Available: {', '.join(all_names[:10])}"
            return JSONResponse({"error": f"agent '{name}' not found.{hint}"}, status_code=404)
        from app.antigravity_acp import ensure_interactive_input
        try:
            ensure_interactive_input(getattr(session, "model", ""), provenance, target_session=session)
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=403)
        task_state = None
        task_match = re.match(r"^\s*#(\d+)\s*:\s*", req.message)
        durable = await asyncio.to_thread(__import__("app.db", fromlist=["get_session"]).get_session, session.id)
        if req.sender and not durable:
            return JSONResponse({"error": "durable session binding is required"}, status_code=409)
        durable_task_id = (durable or {}).get("task_id") or ""
        if req.sender and not durable_task_id and not (
            getattr(session, "backend_type", "") == "antigravity"
            and bool((durable or {}).get("is_orchestrator"))
        ):
            if req.sender != durable.get("parent_name", ""):
                return JSONResponse(
                    {"error": "only the durable parent may assign a task"}, status_code=403,
                )
            from app import tm as _tm
            title = re.sub(r"^\s*#\d+\s*:\s*", "", req.message).strip() or req.message.strip()
            worktree_path = getattr(session, "worktree_path", "") or ""
            branch = str(getattr(session, "branch", "") or "")
            start_task_branch = bool(
                worktree_path and (
                    getattr(session, "needs_switch", False)
                    or branch.startswith(("task-adhoc/", "adhoc-"))
                )
            )
            assignment_base = ""
            try:
                created = await asyncio.to_thread(_tm.create_task_for_scope, req.scope, title)
                if start_task_branch:
                    from app.workspace import branch_wip_status, resolve_base_branch

                    try:
                        assignment_base = await asyncio.to_thread(
                            resolve_base_branch, worktree_path, "main",
                        )
                        branch_state = await asyncio.to_thread(
                            branch_wip_status, worktree_path, assignment_base,
                        )
                    except (OSError, RuntimeError, ValueError) as error:
                        return JSONResponse(
                            {
                                "error": (
                                    "worker base is stale relative to current main; "
                                    f"branch left unchanged: {error}"
                                )
                            },
                            status_code=409,
                        )
                    if branch_state.get("error"):
                        return JSONResponse(
                            {
                                "error": (
                                    "worker base is stale relative to current main; "
                                    f"branch left unchanged: {branch_state['error']}"
                                )
                            },
                            status_code=409,
                        )
                    if branch_state["uncommitted"] or branch_state["unmerged_commits"]:
                        return JSONResponse(
                            {
                                "error": (
                                    "worker base is stale relative to current main; "
                                    f"branch left unchanged ({len(branch_state['uncommitted'])} "
                                    "uncommitted file(s), "
                                    f"{len(branch_state['unmerged_commits'])} unmerged commit(s)). "
                                    "Merge or resolve the existing work before assigning a new task."
                                )
                            },
                            status_code=409,
                        )
                # Taskless workers created before task binding are on an adhoc branch.
                # Switch before the binding CAS so a failed switch leaves an honest new task.
                if start_task_branch:
                    from app.workspace import switch_worktree_branch
                    switched = await asyncio.to_thread(
                        switch_worktree_branch, session.worktree_path,
                        f"task-{created.get('par') or created['par_number']}/{session.name}",
                        assignment_base,
                        expect_absent=True,
                    )
                    if not switched.get("ok"):
                        return JSONResponse(
                            {
                                "error": (
                                    "worker base is stale or task branch switch failed; "
                                    f"original branch was preserved: {switched.get('error') or 'no detail'}"
                                )
                            },
                            status_code=409,
                        )
                    session.needs_switch = False
                    session.base_branch = assignment_base
                    session.branch = switched.get("branch") or (
                        f"task-{created.get('par') or created['par_number']}/{session.name}"
                    )
                    from app.db import update_session_lifecycle
                    await asyncio.to_thread(
                        update_session_lifecycle,
                        session.id,
                        branch=session.branch,
                        base_branch=assignment_base,
                        task_id="",
                        needs_switch=False,
                    )
                task_state = await asyncio.to_thread(
                    _tm.bind_task_to_session, req.scope, session.id,
                    created.get("par") or str(created["par_number"]),
                )
                session.task_id = created.get("par") or str(created["par_number"])
                task_state["auto_created"] = True
            except (ValueError, RuntimeError) as error:
                return JSONResponse({"error": str(error)}, status_code=409)
            if task_match:
                clean_message = re.sub(r"^\s*#\d+\s*:\s*", "", req.message).strip()
                req = req.model_copy(update={
                    "message": f"[Task #{created.get('par') or created['par_number']}] "
                    f"{clean_message}"
                })
        elif req.sender and task_match and durable_task_id:
            if task_match.group(1) != str(durable_task_id).lstrip("#"):
                return JSONResponse(
                    {"error": f"worker is bound to task #{durable_task_id}"}, status_code=409,
                )
        if not req.wake and busy:
            await _enqueue_for_busy_session(session, name, req, provenance)
            result = {"ok": True, "queued": True}
            if task_state:
                result["task"] = task_state
            return result
        # #219 T1b, ГЕЙТ 1 из 2: явный отчёт ребёнка родителю. Второй гейт —
        # `session_turns.fire_auto_report` (молчаливое завершение хода). Прочие
        # девять вызовов `manager.send` не трогаем: среди них `[Background job
        # FAILED]` и живой ввод из Telegram (грабля #154).
        if req.sender:
            from app import fan_barrier
            # #231 T6: полнота сводки — свойство КОДА. Редьюсер, забывший правило
            # «не сокращай», теряет отчёты детей, поэтому манифест приклеивается
            # всегда, а его собственный текст может быть только ДОБАВКОЙ.
            reducer_fan = fan_barrier.peek_summary(req.sender, req.scope)
            if reducer_fan:
                manifest = fan_barrier.manifest_text(reducer_fan)
                body = f"{req.message}\n\n{manifest}" if req.message else manifest
                provenance = MessageProvenance(
                    origin="agent", senders=(req.sender,),
                    subtype="fan_summary", ref=reducer_fan,
                )
                await _send_unkeyed(
                    session, body, provenance=provenance,
                    **({"message_kind": req.message_kind} if req.message_kind else {}),
                )
                # Гасим ПОСЛЕ доставки: сбой между пометкой и отправкой уничтожил бы
                # манифест навсегда, а повтор всего лишь пришлёт его дважды (#158).
                fan_barrier.mark_summarised(reducer_fan)
                return {"ok": True, "fan_id": reducer_fan}
            if (
                fan_barrier.should_buffer(req.sender, req.message_kind)
                and fan_barrier.is_terminal_report(req.message_kind)
            ):
                # #276: терминальность — только явный kind, не факт вызова и не
                # слово DONE в тексте. Вопросы и статусы идут ниже,
                # к обычной доставке, и барьер не тратят.
                # #231 T6: ребёнок с невыданным входом не терминален. Проверка стоит
                # ВНУТРИ транзакции `record_terminal` — раздельные «посмотреть» и
                # «зафиксировать» пропускают `wake=False`, легший между ними.
                released = fan_barrier.record_terminal(
                    req.sender,
                    req.message_kind,
                    summary=req.message,
                    require_drained_scope=req.scope,
                )
                if released:
                    fan_id = fan_barrier.fan_id_for_child(
                        req.sender, include_released=True
                    )
                    if fan_id:
                        # #231 T6: сводку собирает редьюсер, если он назначен. Дорогой
                        # участник просыпается один раз и уже на готовое.
                        target = session
                        reducer = fan_barrier.reducer_of(fan_id)
                        if reducer:
                            target = await manager.ensure_loaded(reducer, req.scope) or session
                        provenance = MessageProvenance(
                            origin="platform", senders=("Orchestra",),
                            subtype="fan_manifest", ref=str(fan_id or ""),
                        )
                        await _send_unkeyed(
                            target, fan_barrier.manifest_text(fan_id),
                            provenance=provenance,
                        )
                return {"ok": True, "buffered": not released,
                        "parent_name": session.parent_name or ""}
        msg = f"[from:{req.sender}] {req.message}" if req.sender else req.message
        if req.sender:
            msg += manager._context_warning(req.sender)
            if hasattr(session, 'last_task_sender'):
                session.last_task_sender = req.sender
        # Время ставится КАЖДОМУ входящему, включая агентские: юзер требует видеть,
        # когда сообщение написано, а не только от кого (28.08). Раньше метку получал
        # только он сам, и в ленте нельзя было отличить свежий отчёт от вчерашнего.
        msg = add_user_message_time_prefix(msg)
        send_result = await _send_unkeyed(
            session, msg, provenance=provenance,
            **({"message_kind": req.message_kind} if req.message_kind else {}),
        )
        pn = session.parent_name or ""
        from app.restart_drain import Parked

        if isinstance(send_result, Parked):
            parked_resp = {
                "ok": True,
                "parked": True,
                "delivery_id": send_result.delivery_id,
                "parent_name": pn,
            }
            if task_state:
                parked_resp["task"] = task_state
            return JSONResponse(parked_resp, status_code=202)
        result = {"ok": True, "parent_name": pn}
        if task_state:
            result["task"] = task_state
        return result
    except LifecycleQuarantineError as e:
        return JSONResponse({"ok": False, "error": e.envelope()}, status_code=409)
    except CodexWriterConflictError as e:
        return JSONResponse({"ok": False, "error": e.envelope()}, status_code=409)
    except QuotaGateError as e:
        return JSONResponse(e.envelope(), status_code=e.status_code)
    except sqlite3.DatabaseError:
        from app import message_deliveries

        verification_succeeded = False
        try:
            delivery_id = message_deliveries._validate_id(req.delivery_id)
            committed = await run_in_threadpool(message_deliveries._row, delivery_id)
        except (ValueError, sqlite3.DatabaseError):
            committed = None
        else:
            verification_succeeded = True
        if req.delivery_id.strip() and not verification_succeeded:
            return JSONResponse(
                {
                    "error": {
                        "code": "DELIVERY_OUTCOME_UNKNOWN",
                        "message": "delivery acceptance could not be reconciled safely",
                        "outcome_unknown": True,
                        "retryable": False,
                        "details": {"commit_state": "VERIFICATION_FAILED"},
                    }
                },
                status_code=503,
            )
        if req.delivery_id.strip() and committed is None:
            return JSONResponse(
                {
                    "error": {
                        "code": "DELIVERY_ACCEPT_REJECTED",
                        "message": "delivery acceptance was not committed; retry is safe",
                        "outcome_unknown": False,
                        "retryable": True,
                        "details": {"commit_state": "NOT_COMMITTED"},
                    }
                },
                status_code=503,
            )
        raise
    except (RuntimeError, KeyError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.error(f"send_message failed for {name}: {e}", exc_info=True)
        return JSONResponse({"error": f"Send failed: {e}"}, status_code=500)


@router.get("/api/sessions/{name}/queued-messages")
async def get_queued_messages(name: str, request: Request = None):
    """Pending mailbox entries, including current-turn recovery copies.

    A Codex steering backup is already submitted to the current turn, unlike an
    after-turn message. Neither a backup nor a claim proves final delivery.
    """
    from app import mailbox

    scope = (request.query_params.get("scope", "") if request is not None else "").strip()
    if not scope:
        return JSONResponse({"error": "scope is required"}, status_code=400)
    messages = []
    for item in mailbox.pending(name, scope):
        provenance = item["provenance"]
        if provenance.origin != "user" and provenance.subtype != "dashboard":
            continue
        state = {
            "codex_steer_backup": "current_turn",
            "codex_steer_backup_pending": "current_turn_unconfirmed",
        }.get(provenance.subtype, "after_turn")
        if item["claimed_at"] is not None:
            state = "handing_off"
        messages.append({
            "id": item["id"],
            "body": item["body"],
            "created_at": item["created_at"],
            "claimed": item["claimed_at"] is not None,
            "state": state,
            "cancellable": state == "after_turn",
        })
    return {
        "ok": True,
        "messages": messages,
    }


@router.delete("/api/sessions/{name}/queued-messages/{message_id}")
async def cancel_queued_message(name: str, message_id: int, request: Request = None):
    """Cancel an after-turn message while its turn-end delivery has not claimed it."""
    from app import mailbox

    scope = (request.query_params.get("scope", "") if request is not None else "").strip()
    if not scope:
        return JSONResponse({"error": "scope is required"}, status_code=400)
    return {"ok": True, "cancelled": await run_write(mailbox.cancel, message_id, name, scope)}


@router.get("/api/message-deliveries/{delivery_id}")
async def get_message_delivery_status(delivery_id: str, request: Request = None):
    """Return a direct-message receipt only to its MCP owner or an operator."""
    return await run_in_threadpool(_message_delivery_status, delivery_id, request)


def _message_delivery_status(delivery_id: str, request: Request | None):
    from app import message_deliveries
    from app.auth import validate_session

    if request is None:
        return keyed_auth_required()
    if _workflow(request):
        return request.state.workflow_receipt
    if validate_session(request.cookies.get("session", "")):
        try:
            row = message_deliveries._row(message_deliveries._validate_id(delivery_id))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if row is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return message_deliveries._resource(row, acceptance="ALREADY_ACCEPTED")

    from app.mcp_proof import check_mcp_proof

    handoff = _keyed_handoff(request)
    source_id = request.headers.get("x-orchestra-session-id", "").strip()
    proof = request.headers.get("x-orchestra-mcp-proof", "")
    source = get_session_row(source_id) if source_id else None
    if not handoff and (not source or not check_mcp_proof(source_id, proof)):
        return keyed_auth_required()
    try:
        validated_id = message_deliveries._validate_id(delivery_id)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    row = message_deliveries._row(validated_id)
    if row is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    if handoff:
        if row["source_principal"] != f"internal:{handoff}":
            return keyed_auth_required()
    elif row["source_session_id"] != source_id:
        return keyed_auth_required()
    return message_deliveries._resource(row, acceptance="ALREADY_ACCEPTED")


def _delivery_caller(request: Request | None) -> tuple[bool, str] | None:
    """(оператор?, id сессии-отправителя) либо None, если вызывающий не подтверждён."""
    from app.auth import validate_session
    from app.mcp_proof import check_mcp_proof

    if request is None:
        return None
    if validate_session(request.cookies.get("session", "")):
        return True, ""
    source_id = request.headers.get("x-orchestra-session-id", "").strip()
    proof = request.headers.get("x-orchestra-mcp-proof", "")
    if source_id and get_session_row(source_id) and check_mcp_proof(source_id, proof):
        return False, source_id
    return None


@router.get("/api/message-deliveries")
async def list_waiting_message_deliveries(request: Request = None):
    """Доставки, ждущие снятия гейта квот: свои — для агента, все — для оператора."""
    from app import message_deliveries

    caller = _delivery_caller(request)
    if caller is None:
        return keyed_auth_required()
    operator, source_id = caller
    return {"waiting": message_deliveries.list_waiting_deliveries(None if operator else source_id)}


@router.post("/api/message-deliveries/{delivery_id}/cancel")
async def cancel_message_delivery(delivery_id: str, request: Request = None):
    """Отменить ещё не ушедшую доставку (ждущую квоту или стоящую в очереди)."""
    from app import message_deliveries

    caller = _delivery_caller(request)
    if caller is None:
        return keyed_auth_required()
    operator, source_id = caller
    try:
        resource, status = message_deliveries.cancel_message_delivery(
            delivery_id, None if operator else source_id,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if status == 404:
        from app import initial_deliveries

        try:
            resource, status = initial_deliveries.cancel_initial_delivery(
                delivery_id, None if operator else source_id,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(resource, status_code=status)


@router.get("/api/pending-deliveries")
async def list_pending_deliveries(target: str = "", request: Request = None):
    """One-shot cleanup view of the authenticated sender's held deliveries."""
    from app import message_deliveries

    caller = _delivery_caller(request)
    if caller is None:
        return keyed_auth_required()
    _operator, source_id = caller
    if not source_id:
        # An operator cookie has no sender identity; do not expose other callers.
        return {"deliveries": []}
    return {"deliveries": message_deliveries.list_pending_deliveries(source_id, target)}


def _compact_supervisor(request: Request, name: str, scope: str) -> tuple[dict, dict] | None:
    """Bind the proof to a live supervisor and the current owner of this name."""
    from app.mcp_proof import is_root_orchestra_orchestrator
    from app.prompting import is_orchestrator_role
    from app.session_state import ACTIVE_SESSION_STATUSES

    source = _verified_mcp_session(request)
    if (not source or source.get("status") not in ACTIVE_SESSION_STATUSES
            or source.get("is_orchestrator") != 1 or not is_orchestrator_role(source.get("role") or "")
            or not (source.get("name") or "").strip() or not scope):
        return None
    target = get_session_by_name(name, scope)
    if not target or target["id"] == source["id"] or target["status"] not in ACTIVE_SESSION_STATUSES:
        return None
    # A renamed or recycled parent name alone cannot confer control.
    if not is_root_orchestra_orchestrator(request) and (
        source["scope"] != scope or target["parent_id"] != source["id"]
        or (target["parent_name"] and target["parent_name"] != source["name"])
    ):
        return None
    return source, target


async def _acp_compact_provenance(
    request: Request | None, name: str, scope: str, session: AgentSession,
) -> MessageProvenance | None:
    from app.mcp_proof import PROOF_HEADER
    from app.models import backend_for_model, execution_backend_for_model, provider_account_for_model

    # A callback carrying MCP identity stays an agent even with a dashboard cookie.
    if request is not None and (
        "x-orchestra-session-id" in request.headers or PROOF_HEADER in request.headers
    ):
        verified = await asyncio.to_thread(_compact_supervisor, request, name, scope)
        if not verified:
            return None
        source, target = verified
        # Loading can race a rename, reparent or model change. Check the actual
        # object again after the last await, before handing it the authorization.
        fields = ("id", "name", "scope", "model", "parent_id", "parent_name")
        if any(getattr(session, key, None) != target[key] for key in fields):
            return None
        if (session.backend_type != "antigravity" or session.profile not in ("", "personal")
                or target["profile"] not in ("", "personal")):
            return None
        model = session.model
        try:
            if (not model or not model.startswith("hub-gemini-") or backend_for_model(model) != "hub"
                    or execution_backend_for_model(model) != "antigravity"
                    or provider_account_for_model(model)):
                return None
        except ValueError:  # Unknown or retired catalog entry.
            return None
        return MessageProvenance("agent", (source["name"],), "manual_compact")

    caller = _delivery_caller(request)
    if caller and caller[0]:
        return MessageProvenance("user", ("operator",), "manual_compact")
    return None


@router.post("/api/sessions/{name}/compact")
async def compact_session(name: str, req: ScopeRequest, request: Request = None):
    resolved_scope, error_response = await asyncio.to_thread(
        _resolve_authorized_scope, request, req.scope,
    )
    if error_response is not None:
        return error_response
    session = await manager.ensure_loaded(name, resolved_scope)
    if not session:
        return _worker_not_found(name, resolved_scope)
    if session.status.value == "running":
        return JSONResponse({"error": "agent is running, wait for idle"}, status_code=400)
    try:
        if session.backend_type == "antigravity":
            from app.models import enforce_scope_policy

            provenance = await _acp_compact_provenance(request, name, resolved_scope, session)
            if provenance is None:
                return JSONResponse({"error": "antigravity_interactive_only: operator compact required"}, status_code=403)
            if (getattr(session, "name", name) != name
                    or getattr(session, "scope", resolved_scope) != resolved_scope):
                return JSONResponse({"error": "compact target changed"}, status_code=403)
            try:
                enforce_scope_policy(getattr(session, "model", ""), resolved_scope)
            except ValueError:
                return JSONResponse({"error": "scope_pinned: compact refused by scope policy"}, status_code=403)
            result = await session.compact(provenance=provenance)
        else:
            result = await session.compact()
    except QuotaGateError as error:
        return JSONResponse(error.envelope(), status_code=error.status_code)
    return result


@router.get("/api/sessions/{name}/session-history")
async def session_history(name: str, scope: str = ""):
    session = await manager.ensure_loaded(name, scope)
    if not session:
        return _worker_not_found(name, scope)
    return {
        "current_session_id": session.session_id,
        "history": session.session_id_history,
    }


@router.post("/api/sessions/{name}/rollback-session")
async def rollback_session(name: str, req: ScopeRequest, index: int = -1, request: Request = None):
    scope, error_response = await asyncio.to_thread(_resolve_authorized_scope, request, req.scope)
    if error_response is not None:
        return error_response
    surface = _authorized_model_surface(request)
    session = await manager.ensure_loaded(name, scope)
    if not session:
        return _worker_not_found(name, scope)

    async with session._lifecycle_lock:
        if session.name != name or session.scope != scope:
            return JSONResponse({"error": "rollback target changed"}, status_code=409)
        if session.status.value == "running":
            return JSONResponse({"error": "agent is running"}, status_code=400)
        source_profile = claude_profile_for_model(session.model)
        if source_profile is not None and session._compacting:
            return JSONResponse({"error": "cannot roll back while compacting"}, status_code=409)
        if not session.session_id_history:
            return JSONResponse({"error": "no session history"}, status_code=400)
        try:
            entry = session.session_id_history[index]
        except IndexError:
            return JSONResponse({"error": f"invalid index {index}"}, status_code=400)

        if claude_profile_for_model(entry.get("model")) != source_profile:
            return JSONResponse({"error": "rollback requires the same Claude profile owner"}, status_code=403)
        restore_route = bool(entry.get("runtime") and entry.get("model"))
        rollback_model = entry["model"] if restore_route else session.model
        try:
            enforce_scope_policy(rollback_model, scope)
            if source_profile is not None:
                ensure_claude_profile_admitted(get_model_spec(rollback_model), surface=surface, scope=scope)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        old_sid = session.session_id
        await session._disconnect_backend()
        session.session_id = entry["session_id"]
        if restore_route:
            session.backend_type = entry["runtime"]
            session.model = rollback_model
            session.runtime_handoff = ""
        if source_profile is not None:
            session.claude_profile_surface = surface
        session._persist()
        return {
            "ok": True,
            "rolled_back_to": entry["session_id"],
            "previous": old_sid,
            "runtime": session.backend_type,
            "model": session.model,
            "compacted_at": entry.get("compacted_at"),
        }


@router.post("/api/sessions/{name}/restart-cli")
async def restart_cli(name: str, req: ScopeRequest):
    from app import message_deliveries
    from app.manager import _wait_owned_task

    session = await manager.ensure_loaded(name, req.scope)
    if not session:
        return _worker_not_found(name, req.scope)
    delivery_lock = message_deliveries._target_delivery_locks.setdefault(session.id, asyncio.Lock())
    manager_lock = manager.get_session_lock(session.id)
    # Fail before mutation, rather than queue a restart behind a send and then
    # unexpectedly interrupt the newly started turn. Uncontended asyncio locks
    # acquire without yielding; this order matches the delivery runner.
    async def restart_locked():
        locks = (delivery_lock, manager_lock, session._lifecycle_lock)
        if any(lock.locked() for lock in locks):
            return JSONResponse({"error": "target is busy; CLI restart made no changes"}, status_code=409)
        async with delivery_lock, manager_lock, session._lifecycle_lock:
            session._turn_start_cancel_gen += 1
            session._manually_interrupted = True
            session._cancel_precompact_timer("restart_cli")
            # The killed CLI may have dropped steers it had not yet added to the
            # turn, and the cancelled listener publishes no failed terminal event.
            cut_turn = getattr(session._backend, "active_turn_id", None)
            await session._disconnect_backend()
            settled = await message_deliveries.recover_message_deliveries(target_session_id=session.id)
            if isinstance(cut_turn, str) and cut_turn:
                await session._turns.recover_failed_turn_steers(cut_turn)
            session.status = AgentStatus.IDLE
            session._persist()
        if session._pending_messages:
            session._spawn_bg(session._flush_pending())
        return {"ok": True, "unreconciled_deliveries": settled}

    # A disconnected HTTP client must not release the locks while a SQLite
    # recovery thread or runtime teardown is still operating on this session.
    task = asyncio.create_task(restart_locked())
    await _wait_owned_task(task)
    return task.result()


@router.post("/api/sessions/{name}/clear-session")
async def clear_session(name: str, req: ScopeRequest):
    """Drop the conversation thread: next turn starts with an empty history.

    Unlike restart-cli (reconnects the backend but keeps session_id), this
    forgets the thread entirely. The worktree, branch and prompt are untouched.
    """
    session = await manager.ensure_loaded(name, req.scope)
    if not session:
        return _worker_not_found(name, req.scope)
    if session.status.value == "running":
        return JSONResponse({"error": "agent is running"}, status_code=400)
    old_sid = session.session_id
    await session._disconnect_backend()
    session._cancel_precompact_timer("session_clear")
    session.session_id = ""
    session.runtime_handoff = ""
    session.history_import_source = None
    session.last_summary = ""
    session._last_context = empty_context()
    session._prompt_injected = False
    session.status = AgentStatus.IDLE
    session._persist()
    session._log("status", "Conversation context cleared. The next turn starts fresh.")
    return {"ok": True, "cleared": old_sid}


@router.post("/api/sessions/{name}/interrupt")
async def interrupt_session(name: str, req: ScopeRequest):
    from app.pulse import stop_target
    await run_write(stop_target, name, req.scope)
    found = manager.get_by_name(name, req.scope)
    if not found or not found.loaded:
        return JSONResponse({"error": "agent not running"}, status_code=404)
    await manager.interrupt(found.id)
    return {"ok": True}


@router.post("/api/sessions/{name}/stop")
async def stop_session(name: str, req: ScopeRequest, request: Request = None):
    resolved_scope, error_response = await asyncio.to_thread(
        _resolve_authorized_scope, request, req.scope,
    )
    if error_response is not None:
        return error_response
    found = manager.get_by_name(name, resolved_scope)
    if _wrong_workflow_target(request, found.id if found else None):
        return JSONResponse({"error": "workflow target changed"}, status_code=403)
    if not found or not found.loaded:
        return JSONResponse({"error": "agent not running"}, status_code=404)
    if _workflow(request):
        from app.workflow_runs import restart_pending
        if restart_pending(found.id):
            return JSONResponse({"error": "restart recovery in progress"}, status_code=409)
    await manager.stop_worker(found.id)
    return {"ok": True}


@router.post("/api/sessions/{name}/description")
async def update_description(name: str, req: dict):
    scope = req.get("scope", "")
    desc = req.get("description", "")
    if not manager.update_session_fields(name, scope, description=desc):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"ok": True}


@router.post("/api/sessions/{name}/tg_topic")
async def update_tg_topic(name: str, req: dict):
    scope = req.get("scope", "")
    enabled = bool(req.get("enabled", False))
    if not manager.update_session_fields(name, scope, tg_topic=enabled):
        return JSONResponse({"error": "not found"}, status_code=404)
    topic_updater = getattr(manager, "tg_topic_updater", None)
    if topic_updater:
        await topic_updater(name)
    return {"ok": True, "tg_topic": enabled}


@router.post("/api/sessions/{name}/prompt")
async def update_prompt(name: str, req: dict):
    scope = req.get("scope", "")
    prompt = req.get("system_prompt", "")
    if not manager.update_session_fields(name, scope, system_prompt=prompt):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"ok": True}


@router.post("/api/sessions/{name}/owned-dirs")
async def update_owned_dirs(name: str, req: dict):
    scope = req.get("scope", "")
    raw = req.get("owned_dirs", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        return JSONResponse({"error": "owned_dirs must be a JSON array"}, status_code=400)
    found = manager.get_by_name(name, scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    from app.manager import LockBusy, wait_for_session_lock

    def _busy(status: str) -> JSONResponse:
        return JSONResponse(
            {
                "error": f"worker is {status} — ownership changes only on idle. Its turn "
                "is already editing under the current ownership; wait for idle or "
                "stop_worker first",
            },
            status_code=409,
        )

    if found.status.value != "idle":
        return _busy(found.status.value)
    try:
        # The status is re-checked under the lock: without it the prompt of a turn
        # that started meanwhile would be rewritten mid-flight.
        async with wait_for_session_lock(
            manager.get_session_lock(found.id),
            what="set_worker_owned_dirs", worker=name,
        ):
            # Re-resolve INSIDE the lock. `found` was hydrated before it, and a
            # concurrent loader (`_get_or_load` takes this same lock) may have registered
            # the authoritative live session since. Writing through the stale detached
            # copy would leave the DB updated while the running session — and its prompt —
            # kept the old boundary.
            found = manager.get_by_name(name, scope) or found
            async with AsyncExitStack() as stack:
                if found.loaded:
                    await stack.enter_async_context(found._lifecycle_lock)
                if found.status.value != "idle":
                    return _busy(found.status.value)
                applied = await manager.apply_owned_dirs(found, raw)
    except LockBusy as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    return {"ok": True, "owned_dirs": applied}


class CodexSpeedRequest(BaseModel):
    scope: str
    speed: Literal["standard", "fast"]


@router.post("/api/sessions/{name}/codex-speed")
async def set_codex_speed(name: str, req: CodexSpeedRequest, request: Request):
    from app.auth import is_auth_enabled, validate_session
    from app.codex_speed import CODEX_FAST_ALLOWANCE
    from app.db import set_session_codex_speed

    # Native agents authenticate with an internal token. Speed changes that
    # multiply subscription consumption require a dashboard session.
    if request.headers.get("authorization") or (
        is_auth_enabled() and not validate_session(request.cookies.get("session", ""))
    ):
        return JSONResponse({"error": "dashboard authentication required"}, status_code=403)
    found = manager.get_by_name(name, req.scope)
    if found is None:
        return _worker_not_found(name, req.scope)
    session_id = found.id
    async with manager.get_session_lock(session_id):
        found = manager.get_by_name(name, req.scope)
        if found is None or found.id != session_id:
            return _worker_not_found(name, req.scope)
        async with found._lifecycle_lock:
            if found.backend_type != "codex" or found.model not in CODEX_FAST_ALLOWANCE:
                return JSONResponse({"error": "Fast is unavailable for this model"}, status_code=409)
            await found._drain_persist()
            async def apply_speed() -> bool:
                updated = await asyncio.to_thread(set_session_codex_speed, found.id, found.model, req.speed)
                if updated:
                    found.codex_speed = req.speed
                return updated

            write = asyncio.create_task(apply_speed())
            try:
                updated = await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
            if not updated:
                return JSONResponse({"error": "session changed; refresh and retry"}, status_code=409)
            return {"codex_speed": found.codex_speed}


@router.post("/api/sessions/{name}/change-model")
async def change_model(name: str, req: dict, request: Request = None):
    raw_scope = req.get("scope", "")
    scope, error_response = await asyncio.to_thread(
        _resolve_authorized_scope, request, raw_scope,
    )
    if error_response is not None:
        return error_response
    surface = _authorized_model_surface(request)
    effort = req.get("effort")
    if effort == "persistent" or req.get("persistent_deadline_seconds") is not None:
        return JSONResponse({"error": "persistent mode requires a new worker admission"}, status_code=400)
    new_model = req.get("model", "")
    if not isinstance(new_model, str) or not new_model.strip():
        return JSONResponse({"error": "model required"}, status_code=400)
    if not isinstance(req.get("clean_handoff", False), bool):
        return JSONResponse({"error": "clean_handoff must be a boolean"}, status_code=400)
    try:
        new_model = resolve_model(new_model)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if new_model not in MODELS:
        return JSONResponse({"error": f"unknown model: {new_model}"}, status_code=400)
    try:
        validate_model_change_effort(new_model, effort)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        ensure_hub_worker_allowed(new_model, scope=scope)
        # Isolated accounts enforce `allowed_scopes` and pinned scopes enforce
        # `scope_policies`; other routes keep the established gate signature.
        isolated_profile = claude_profile_for_model(new_model)
        profile_scope = scope_gate_kwargs(new_model, scope)
        if surface == "agents":
            ensure_spawn_allowed(new_model, model_reason=req.get("model_reason") or "", **profile_scope)
        else:
            ensure_dashboard_visible(new_model, **profile_scope)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    found = await manager.ensure_loaded(name, scope)
    if not found:
        return _worker_not_found(name, scope)
    options = {key: req[key] for key in ("model_reason", "clean_handoff") if key in req}
    if isolated_profile is not None:
        options.update(authorized_scope=scope, claude_profile_surface=surface)
    if effort is not None:
        options["effort"] = effort
    result = await found.change_model(new_model, **options)
    if not result.get("ok"):
        return JSONResponse(result, status_code=403 if result.get("error_code") == "persistent" else 409)
    if "argon" in new_model.lower() and not getattr(found, "tg_topic", False):
        manager.update_session_fields(name, found.scope or scope, tg_topic=True)
        topic_updater = getattr(manager, "tg_topic_updater", None)
        if topic_updater:
            await topic_updater(name)
    if result.get("changed"):
        from app import quota_queue

        try:
            await quota_queue.release_waiting()
        except Exception:
            logger.exception("quota release after worker model change failed")
    return result


@router.post("/api/sessions/{session_id}/handoffs/{handoff_id}/events")
async def runtime_handoff_events(
    session_id: str, handoff_id: str, request: Request, req: dict,
):
    import json

    from app.auth import require_operator_csrf
    from app.runtime_history import (
        resolve_runtime_handoff_events,
        runtime_packet_sha256,
        runtime_snapshot_sha256,
    )

    require_operator_csrf(request)
    handoff = get_runtime_handoff(handoff_id)
    if not handoff or handoff["session_id"] != session_id:
        return JSONResponse({"error": "handoff not found"}, status_code=404)
    try:
        event_ids = [int(value) for value in req.get("event_ids", [])]
        _snapshot_id, rows = get_history_logs(session_id)
        packet = json.loads(handoff["packet_json"])
        if (
            packet.get("integrity")
            and runtime_packet_sha256(packet) != handoff["packet_sha256"]
        ):
            raise ValueError("runtime handoff packet checksum mismatch")
        raw_refs = packet.get("raw_event_refs") or {}
        packet_snapshot_sha256 = str(raw_refs.get("snapshot_sha256") or "")
        if packet_snapshot_sha256:
            actual_snapshot_sha256 = runtime_snapshot_sha256(
                rows, snapshot_id=int(handoff["snapshot_log_id"])
            )
            if (
                packet_snapshot_sha256 != handoff["snapshot_sha256"]
                or actual_snapshot_sha256 != packet_snapshot_sha256
            ):
                raise ValueError("runtime handoff snapshot checksum mismatch")
        referenced = raw_refs.get("event_ids")
        events = resolve_runtime_handoff_events(
            rows,
            event_ids=event_ids,
            caller_session_id=session_id,
            owner_session_id=session_id,
            snapshot_id=int(handoff["snapshot_log_id"]),
            referenced_ids=referenced,
        )
    except (TypeError, ValueError, PermissionError) as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    return {"events": events}


def _rename_parent_references(parent_id: str, old_name: str, new_name: str) -> int:
    """Дети ссылаются на родителя ИМЕНЕМ (`sessions.parent_name`), и по нему же идёт
    авто-репорт. Родителя переименовали → ссылка указывает в пустоту, а если имя займёт
    другой агент — на ЧУЖУЮ живую сессию. Ищем детей по неизменяемому `parent_id` (#82).
    """
    from app.db import _conn

    with _conn() as c:
        cur = c.execute(
            "UPDATE sessions SET parent_name=? WHERE parent_id=? AND parent_name=?",
            (new_name, parent_id, old_name),
        )
        updated = cur.rowcount
    for child in manager.sessions.values():
        if child.parent_id == parent_id and child.parent_name == old_name:
            child.parent_name = new_name
            # У ребёнка старое имя родителя лежит в PARENT_NAME его MCP-подпроцесса.
            manager.refresh_identity(child)
    return updated


@router.post("/api/sessions/{name}/rename")
async def rename_session(name: str, req: dict):
    scope = req.get("scope", "")
    new_name = req.get("new_name", "").strip()
    if not new_name:
        return JSONResponse({"error": "new_name required"}, status_code=400)
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,49}$", new_name):
        return JSONResponse({"error": "invalid name: alphanumeric with ._- allowed, 1-50 chars"}, status_code=400)
    found = manager.get_by_name(name, scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    if getattr(found, "effort", None) == "persistent":
        try:
            require_persistent_worker(found.model, is_orchestrator=found.is_orchestrator,
                                      role=found.role, name=new_name)
        except PersistentModeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status_code)
    sid = found.id
    session = manager.sessions.get(sid)
    old_branch = None
    new_branch = None
    from app.db import _conn
    with _conn() as c:
        row = c.execute(
            "SELECT branch, system_prompt, prompt_overlay FROM sessions WHERE id=?", (sid,),
        ).fetchone()
        updates = {"name": new_name}
        if row and row["system_prompt"]:
            updates["system_prompt"] = row["system_prompt"].replace(
                f"Worker name: {name}", f"Worker name: {new_name}"
            ).replace(
                f"Orchestrator: {name}", f"Orchestrator: {new_name}"
            )
        if row and row["prompt_overlay"] is not None:
            updates["prompt_overlay"] = row["prompt_overlay"].replace(
                f"Worker name: {name}", f"Worker name: {new_name}"
            ).replace(
                f"Orchestrator: {name}", f"Orchestrator: {new_name}"
            )
        if row and row["branch"] and row["branch"].endswith(f"/{name}"):
            old_branch = row["branch"]
            new_branch = row["branch"][: -len(name)] + new_name
            updates["branch"] = new_branch
        sets = ", ".join(f"{k}=?" for k in updates)
        try:
            c.execute(f"UPDATE sessions SET {sets} WHERE id=?", (*updates.values(), sid))
        except sqlite3.IntegrityError:
            return JSONResponse({"error": "name already taken"}, status_code=409)
    if session:
        session.name = new_name
        if updates.get("system_prompt"):
            session.system_prompt = updates["system_prompt"]
            session._current_prompt = session._current_prompt.replace(
                f"Worker name: {name}", f"Worker name: {new_name}"
            ).replace(
                f"Orchestrator: {name}", f"Orchestrator: {new_name}"
            )
        if "prompt_overlay" in updates:
            session.prompt_overlay = updates["prompt_overlay"]
        if new_branch:
            session.branch = new_branch
        session._persist()
        # Имя уехало в env MCP-подпроцесса при его старте: без пересборки агент до конца
        # коннекта представляется старым именем (#82).
        manager.refresh_identity(session)
    _rename_parent_references(sid, name, new_name)
    if old_branch and new_branch:
        wt_path = (session.worktree_path if session else None) or found.worktree_path
        if wt_path and Path(wt_path).is_dir():
            import subprocess
            subprocess.run(
                ["git", "branch", "-m", old_branch, new_branch],
                cwd=wt_path, capture_output=True,
            )
    is_orch = session.is_orchestrator if session else found.is_orchestrator
    if is_orch:
        try:
            from app.tg_bridge import rename_orch_topic
            await rename_orch_topic(name, new_name)
        except Exception as e:
            logger.warning(f"TG topic rename failed: {e}")

    return {"ok": True, "old_name": name, "new_name": new_name, "branch": new_branch}


@router.delete("/api/sessions/{name}")
async def delete_session(name: str, scope: str, force: bool = False, request: Request = None):
    if _workflow(request):
        from app.workflow_sdk import clean_wip
        if force or not clean_wip(await session_wip(name, scope)):
            return JSONResponse({"error": "workflow worker has work or unknown WIP"}, status_code=403)
    resolved_scope, error_response = await asyncio.to_thread(
        _resolve_authorized_scope, request, scope,
    )
    if error_response is not None:
        return error_response
    expected_id = request.state.workflow_worker["session_id"] if _workflow(request) else None
    return await archive_session_checked(name, resolved_scope, force, expected_id)


async def archive_session_checked(name: str, scope: str, force: bool, expected_id: str | None):
    started = time.monotonic()
    try:
        found = manager.get_by_name(name, scope)
        if not found:
            return JSONResponse({"error": "not found"}, status_code=404)
        sid = found.id
        if expected_id and sid != expected_id:
            return JSONResponse({"error": "workflow target changed"}, status_code=403)
        if not force:
            if found.loaded and found.status.value == "running":
                return JSONResponse({"error": "worker is running — stop first (or force=true)"}, status_code=400)
            # Orphan-guard: killing a parent with live children leaves them dangling
            # (no kill-cascade). Mirror the change_scope guard — block, force to override.
            children = manager._live_children(name, found.scope or scope)
            if children:
                return JSONResponse({"error": f"worker has {len(children)} live child worker(s): {', '.join(children)}. Kill or merge them first (or force=true)"}, status_code=400)
            wt = found.worktree_path
            if wt and (Path(wt).exists() or Path(wt).is_symlink()):
                env = bounded_git_env(wt)
                status_proc = await asyncio.create_subprocess_exec(
                    "git", "--no-optional-locks", "status", "--porcelain",
                    "--untracked-files=all", cwd=wt, env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(status_proc.communicate(), timeout=5)
                except asyncio.TimeoutError:
                    status_proc.kill()
                    return JSONResponse({"error": "git status timed out in worktree. Use force=true if certain"}, status_code=400)
                # Git can exit successfully after skipping unreadable directories.
                if status_proc.returncode != 0 or stderr.strip():
                    return JSONResponse({"error": f"git status failed: {stderr.decode(errors='replace').strip()}. Use force=true if certain"}, status_code=400)
                from app.private_folder import filter_worktree_status
                dirty = await asyncio.to_thread(filter_worktree_status, wt, stdout.decode(errors="replace"))
                if dirty:
                    files = [l[3:] for l in dirty.splitlines()[:10]]
                    return JSONResponse({"error": f"worker has uncommitted changes: {', '.join(files)}. Commit or discard first (or force=true)"}, status_code=400)
                try:
                    base_branch = _session_base_branch(found)
                except ValueError as e:
                    return JSONResponse({"error": str(e)}, status_code=400)
                from app.workspace import branch_content_status
                content_status = await asyncio.to_thread(
                    branch_content_status,
                    wt,
                    base_branch,
                )
                if content_status.get("error"):
                    return JSONResponse(
                        {
                            "error": (
                                f"worker content check failed: {content_status['error']}. "
                                "Use force=true if certain"
                            )
                        },
                        status_code=400,
                    )
                if not content_status["content_merged"]:
                    n = content_status["commits_ahead"]
                    reason = content_status["reason"]
                    return JSONResponse(
                        {
                            "error": (
                                f"worker has {n} commit(s) whose content is not verified in "
                                f"{base_branch} ({reason}). merge_worker first (or force=true)"
                            )
                        },
                        status_code=400,
                    )
    except (WorktreeRemovalError, FileNotFoundError, NotADirectoryError, PermissionError) as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    finally:
        logger.info("archive %s preflight_seconds=%.3f", name, time.monotonic() - started)
    if expected_id:
        from app.workflow_runs import restart_pending
        if restart_pending(sid):
            return JSONResponse({"error": "restart recovery in progress"}, status_code=409)
    removal_started = time.monotonic()
    try:
        await manager.remove(sid, force=force)
    except WorktreeRemovalError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except Exception as e:
        logger.error(f"session remove failed for {name}: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        logger.info("archive %s removal_seconds=%.3f", name, time.monotonic() - removal_started)
    return {"ok": True}


def _merge_not_reached(
    error: str,
    *,
    target_branch: str = "",
    worker_branch: str = "",
    worker_head: str = "",
    http_status: int = 400,
    next_action: dict | None = None,
) -> dict:
    result = {
        "ok": False,
        "state": "failed",
        "commit_point": "not_reached",
        "error": error or "merge rejected without an error detail",
        "target_branch": target_branch,
        "target_before": "",
        "target_after": "",
        "worker_branch": worker_branch,
        "worker_head": worker_head,
        "conflicts": [],
        "_http_status": http_status,
    }
    if next_action is not None:
        result["next_action"] = next_action
    return result


def _legacy_merge_continue_warning(
    worker_name: str, task_id: str, base_branch: str,
) -> dict:
    call = (
        f'switch_worker_branch(name="{worker_name}", task_id="{task_id}", '
        f'from_ref="{base_branch}")'
    )
    return {
        "code": "LEGACY_MERGE_CONTINUE",
        "message": (
            f"merge came from an operation-v1 client: task #{task_id} stays "
            f"in_progress and bound. Repair the worker lifecycle with {call}. "
            "The call is idempotent; reconnect the agent before its next turn."
        ),
    }


async def _persist_lifecycle_quarantine(
    session,
    *,
    branch: str,
    base_branch: str,
    task_id: str = "",
    needs_switch: bool = True,
) -> dict:
    """Persist a fail-closed lifecycle snapshot, retrying one transient failure."""
    errors: list[str] = []
    for _attempt in range(2):
        session.branch = branch
        session.base_branch = base_branch
        session.task_id = task_id
        session.needs_switch = needs_switch
        try:
            await manager.persist_lifecycle(
                session,
                branch=branch,
                base_branch=base_branch,
                task_id=task_id,
                needs_switch=needs_switch,
            )
        except Exception as error:
            errors.append(err_text(error))
            continue
        status = {"ok": True}
        if errors:
            status.update(recovered=True, warning="; ".join(errors))
        return status
    return {
        "ok": False,
        "error": "; ".join(errors) or "lifecycle quarantine persistence failed",
    }


async def apply_merge_finalization(finalization: dict) -> dict:
    """Everything the platform owns AFTER the merge commit point.

    One owner for two callers: the merge that produced the commit, and a same-id replay
    that resumes a DB stage which never landed. Both must be able to run it, and running
    it twice must change nothing the second time.
    """
    from app import tm as _tm
    from app.ia import merge_receipts

    operation_id = str(finalization.get("operation_id") or "")
    if operation_id and merge_receipts.merge_receipt_configured():
        merge_receipts.require_merge_receipt(
            operation_id, finalization=finalization,
        )
    applied = await asyncio.to_thread(_tm.finalize_merge_outcome, finalization)
    out: dict = {"linked_tasks": applied["links"]}
    if applied.get("session_applied"):
        return {**out, "lifecycle_status": {"ok": True}}
    try:
        return await _apply_merge_session(finalization, out)
    except Exception as error:
        # The tracker has already committed. A failed session read or write must
        # never send recovery back through assignment and branch switching.
        out["lifecycle_status"] = {"ok": False, "error": err_text(error)}
        return out


async def _apply_merge_session(finalization: dict, out: dict) -> dict:
    from app.db import get_session
    from app.workspace import switch_worktree_branch

    session_id = finalization["session_id"]
    row = await asyncio.to_thread(get_session, session_id)
    if "assignments" in finalization and (
        not row or row.get("status") == "archived"
        or (row.get("task_id") or "") != finalization["assignments"]["session_task"]
    ):
        out["lifecycle_status"] = {"ok": False, "error": "Merge session binding changed"}
        return out
    session = manager.get(session_id) or (manager._hydrate_row(row) if row else None)
    if session is None:
        out["lifecycle_status"] = {
            "ok": False, "error": f"session '{session_id}' disappeared before finalization",
        }
        return out

    terminal = finalization["terminal_session"]
    target = finalization["target_branch"]
    branch = getattr(session, "branch", "") or ""
    if terminal["task_id"]:
        new_branch = f"task-{terminal['task_id']}/{session.name}"
        try:
            switch = await asyncio.to_thread(
                switch_worktree_branch,
                session.worktree_path, new_branch, target, force=True,
            )
        except Exception as error:
            switch = {
                "ok": False, "state": "failed",
                "error": f"branch switch failed: {err_text(error)}",
            }
        out["switch"] = switch
        if switch.get("ok"):
            branch = switch.get("branch") or new_branch
        else:
            # Задача уже назначена в БД, а ветка не сменилась: воркер обязан остаться
            # с needs_switch, иначе он допишет в уже смерженную ветку.
            out["task_status"] = {
                "ok": False,
                "error": f"task assigned, branch switch failed: {switch.get('error', '')}",
            }
            out["lifecycle_status"] = await _persist_lifecycle_quarantine(
                session, branch=branch, base_branch=target,
                task_id=terminal["task_id"], needs_switch=True,
            )
            return out
        out["task_status"] = {"ok": True, "par": terminal["task_id"]}
    out["lifecycle_status"] = await _persist_lifecycle_quarantine(
        session,
        branch=branch,
        base_branch=target,
        task_id=terminal["task_id"],
        needs_switch=bool(terminal["needs_switch"]),
    )
    return out


async def _finalize_committed_merge(
    *,
    result: dict,
    finalization: dict,
    found,
    operation_id: str,
    row_scope: str,
    merged_commits: dict,
) -> dict:
    """Run the durable checkpoint and the DB stage of a merge that already committed."""
    from app import merge_operations as _ops, tm as _tm
    from app.ia import merge_receipts

    finalization["commits"] = merged_commits
    finalization["target_after"] = result.get("target_after") or ""
    finalization["stage"] = "PENDING"
    if operation_id:
        try:
            await asyncio.to_thread(
                _ops.checkpoint_merge_commit, operation_id, finalization,
            )
        except Exception as error:
            # Первая запись после Git И ЕСТЬ журнал. Потеряли её — состояние БД неизвестно,
            # и восстанавливать его надо из репозитория (trailer + parent + tree), а не
            # повторной попыткой: повтор не отличить от второго мержа.
            detail = err_text(error)
            logger.error(
                "merge checkpoint lost operation_id=%s: %s", operation_id, detail,
            )
            result.update(
                ok=False,
                state="partial",
                commit_point="unknown",
                error=f"first post-commit checkpoint lost: {detail}",
                finalization=finalization,
                finalization_checkpoint_lost=detail,
            )
            return result
    if operation_id and merge_receipts.merge_receipt_configured():
        try:
            result["receipt"] = await asyncio.to_thread(
                merge_receipts.record_merge_receipt,
                operation_id,
                result,
                finalization,
            )
        except Exception as error:
            detail = err_text(error)
            logger.error(
                "merge receipt failed operation_id=%s: %s", operation_id, detail,
            )
            result.update(
                ok=False,
                state="partial",
                commit_point="target_committed",
                error=f"verified merge receipt failed: {detail}",
                finalization=finalization,
            )
            return result
    try:
        applied = await apply_merge_finalization(finalization)
    except Exception as error:
        detail = err_text(error)
        logger.error("merge finalization failed operation_id=%s: %s", operation_id, detail)
        if isinstance(error, _tm.MergeContractChanged):
            result["code"] = "MERGE_CONTRACT_CHANGED"
        result.update(
            ok=False,
            state="partial",
            commit_point="target_committed",
            error=f"merge finalization failed: {detail}",
            finalization=finalization,
        )
        return result
    finalization["stage"] = "APPLIED"
    result.update(applied)
    result["finalization"] = finalization
    return result


async def execute_merge_session(
    *,
    session_id: str,
    expected_name: str,
    expected_scope: str,
    expected_branch: str,
    expected_head: str,
    req: dict,
    expected_target_head: str = "",
) -> dict:
    """Execute a merge for one pinned session identity and own its lock sequence."""
    from app import merge_operations as _ops
    from app import tm as _tm
    from app.db import get_session
    from app.workspace import (
        classify_head_drift,
        inspect_worktree_identity,
        merge_worktree_to_main,
        switch_worktree_branch,
    )

    requested_target = req.get("target", "")
    next_task_id = req.get("next_task_id", "")
    operation_id = str(req.get("operation_id") or "")
    expected_scope = expected_scope.rstrip("/")

    async with manager.get_session_lock(session_id):
        row = await asyncio.to_thread(get_session, session_id)
        if not row or row.get("status") == "archived":
            return _merge_not_reached(
                f"session '{session_id}' not found",
                worker_branch=expected_branch,
                worker_head=expected_head,
                http_status=404,
            )
        row_scope = (row.get("scope") or "").rstrip("/")
        row_branch = row.get("branch") or ""
        if row.get("name") != expected_name or row_scope != expected_scope:
            return _merge_not_reached(
                "session identity changed before merge",
                worker_branch=row_branch,
                worker_head=expected_head,
                http_status=409,
            )

        live = manager.get(session_id)
        if live is not None and (
            live.name != row["name"]
            or live.scope.rstrip("/") != row_scope
            or (live.branch or "") != row_branch
        ):
            return _merge_not_reached(
                "loaded session disagrees with its durable identity",
                worker_branch=live.branch or "",
                worker_head=expected_head,
                http_status=409,
            )
        found = live or manager._hydrate_row(row)
        prior_task_id = str(getattr(found, "task_id", "") or row.get("task_id") or "")
        worktree_path = row.get("worktree_path") or ""
        if not worktree_path:
            return _merge_not_reached(
                "session has no worktree", worker_branch=row_branch, http_status=400,
            )
        if not row_scope:
            return _merge_not_reached(
                "session has no scope", worker_branch=row_branch, http_status=400,
            )

        if expected_branch and row_branch != expected_branch:
            # Разошлись ДВЕ ЗАПИСИ ПЛАТФОРМЫ: колонка sessions.branch и ветка, закреплённая
            # операцией при приёме. Спрашивать git обязательно — только он владеет фактической
            # веткой worktree, и сверка записи с записью отказывала на полностью исправной
            # работе, а предписанный «refresh» ничего не писал, так что повтор падал тем же
            # текстом (V-575). Fail-closed: не опросили worktree — отказ.
            try:
                actual_branch, actual_head = await asyncio.to_thread(
                    inspect_worktree_identity, worktree_path,
                )
            except RuntimeError as e:
                return _merge_not_reached(
                    f"session branch record disagrees with this operation "
                    f"(sessions.branch={row_branch or '<empty>'}, operation pinned "
                    f"{expected_branch}) and the worktree could not be inspected: {e}",
                    worker_branch=row_branch,
                    worker_head=expected_head,
                    http_status=409,
                )
            if actual_branch != expected_branch or (
                expected_head and actual_head != expected_head
            ):
                return _merge_not_reached(
                    f"worker branch changed before merge: sessions.branch holds "
                    f"{row_branch or '<empty>'}, this operation pinned {expected_branch}@"
                    f"{expected_head or '<any>'}, git worktree is on "
                    f"{actual_branch}@{actual_head}. Inspect it with worker_wip and start a "
                    f"new merge operation without operation_id — admission re-pins branch and "
                    f"HEAD from the worktree.",
                    worker_branch=actual_branch,
                    worker_head=actual_head,
                    http_status=409,
                )
            # Git подтвердил закреплённую ветку — платформа приводит в порядок СВОЮ запись,
            # git не трогаем. Остальные поля lifecycle остаются как есть: потеря привязки
            # задачи чинится отдельно, здесь только ветка.
            try:
                await manager.persist_lifecycle(
                    found,
                    branch=actual_branch,
                    base_branch=str(row.get("base_branch") or ""),
                    task_id=str(row.get("task_id") or ""),
                    needs_switch=bool(row.get("needs_switch")),
                )
            except Exception as e:
                return _merge_not_reached(
                    f"cannot bring sessions.branch in line with the worktree "
                    f"({row_branch or '<empty>'} → {actual_branch}): {err_text(e)}",
                    worker_branch=actual_branch,
                    worker_head=actual_head,
                    http_status=409,
                )
            row["branch"] = actual_branch
            row_branch = actual_branch

        task_identity = None
        primary_task_identity = None
        primary_task_ref = ""
        project_id = ""
        strict_task_merge = str(req.get("merge_schema_version") or "") == "2"
        from app.ia import merge_receipts

        receipt_required = (
            strict_task_merge and merge_receipts.merge_receipt_configured()
        )
        task_outcome = str(req.get("task_outcome") or "").strip().lower()
        if strict_task_merge:
            if task_outcome not in {"continue", "complete"}:
                return _merge_not_reached(
                    "task_outcome must be 'continue' or 'complete' for merge schema 2",
                    worker_branch=row_branch,
                    worker_head=expected_head,
                    http_status=400,
                )
            if task_outcome == "continue" and next_task_id:
                # Смена задачи — это ЗАКРЫТИЕ текущей и назначение следующей одной
                # транзакцией. `continue` с next_task_id оставил бы текущую открытой
                # и без воркера, то есть ровно ту забывчивость, которую #248 убирает.
                return _merge_not_reached(
                    "next_task_id requires task_outcome='complete'",
                    worker_branch=row_branch,
                    worker_head=expected_head,
                    http_status=400,
                )
            primary_task_ref = str(row.get("task_id") or "").strip()
            explicit_task_ref = str(req.get("task_id") or "").strip()
            if explicit_task_ref and task_outcome != "complete":
                return _merge_not_reached(
                    "explicit task_id requires task_outcome='complete'",
                    worker_branch=row_branch, worker_head=expected_head,
                    http_status=400,
                )
            if explicit_task_ref:
                primary_task_ref = explicit_task_ref
            if not primary_task_ref:
                with _tm._conn() as conn:
                    completed_task_run = conn.execute(
                        "SELECT task_id FROM review_receipts "
                        "WHERE subject_kind='task_run' AND session_id=? "
                        "AND status='completed' ORDER BY requested_at DESC LIMIT 1",
                        (session_id,),
                    ).fetchone()
                name = str(row.get("name") or expected_name)
                action = (
                    "This worker completed its previous task and has unassigned committed "
                    "work. Create or choose an in-progress task, then preserve that work with "
                    f'switch_worker_branch(name="{name}", task_id="<task_id>", '
                    "promote_current=True) before starting a new merge."
                    if completed_task_run else
                    "No completed task run is recorded for this worker. Create or choose an "
                    "in-progress task, then bind it with switch_worker_branch before merging."
                )
                return _merge_not_reached(
                    "session has no bound task",
                    worker_branch=row_branch,
                    worker_head=expected_head,
                    http_status=409,
                    next_action={
                        "code": "PROMOTE_ADHOC_WORK" if completed_task_run else "ASSIGN_TASK",
                        "message": action,
                    },
                )
            try:
                primary_resolution = await asyncio.to_thread(
                    _tm.resolve_scoped_task_identities,
                    row_scope,
                    [primary_task_ref],
                    bound_session_id=(
                        session_id
                        if str(row.get("task_id") or "").strip() and not explicit_task_ref
                        else ""
                    ),
                )
            except ValueError as e:
                return _merge_not_reached(
                    str(e), worker_branch=row_branch, worker_head=expected_head,
                    http_status=409,
                )
            primary_task_identity = primary_resolution["tasks"][0]
            primary_task_ref = primary_resolution["canonical_refs"][0]
            bound_task_ref = str(row.get("task_id") or "").strip()
            if explicit_task_ref and bound_task_ref and (
                bound_task_ref.lstrip("#") != primary_task_ref.lstrip("#")
            ):
                return _merge_not_reached(
                    "task_id cannot override the session's bound task",
                    worker_branch=row_branch, worker_head=expected_head,
                    http_status=409,
                )
            project_id = primary_resolution["project_id"]
        if next_task_id:
            try:
                task_identity = await asyncio.to_thread(
                    _tm.resolve_scoped_task_identity, row_scope, next_task_id,
                )
            except ValueError as e:
                return _merge_not_reached(
                    str(e), worker_branch=row_branch, worker_head=expected_head,
                    http_status=400,
                )
            if not project_id:
                project_id = task_identity["project_id"]
        elif not project_id:
            def _project_for_scope() -> str:
                with _tm._conn() as conn:
                    project = _tm.get_project_by_scope(conn, row_scope)
                return project["id"] if project else ""

            project_id = await asyncio.to_thread(_project_for_scope)

        pinned_head = expected_head
        pinned_branch = expected_branch or row_branch
        if not pinned_head:
            try:
                actual_branch, pinned_head = await asyncio.to_thread(
                    inspect_worktree_identity, worktree_path,
                )
            except RuntimeError as e:
                return _merge_not_reached(
                    str(e), worker_branch=row_branch, http_status=400,
                )
            if pinned_branch and actual_branch != pinned_branch:
                return _merge_not_reached(
                    f"worker branch changed before merge: expected {pinned_branch}, found {actual_branch}",
                    worker_branch=actual_branch,
                    worker_head=pinned_head,
                    http_status=409,
                )
            pinned_branch = actual_branch

        if expected_target_head:
            # Target-aware operations already resolved and persisted this branch/ref at
            # admission. The repository lock rechecks the same pair before mutation.
            target = requested_target or getattr(found, "base_branch", "")
        else:
            try:
                target = await asyncio.to_thread(
                    _session_base_branch, found, requested_target,
                )
            except ValueError as e:
                return _merge_not_reached(
                    str(e), target_branch=requested_target,
                    worker_branch=pinned_branch, worker_head=pinned_head,
                    http_status=400,
                )

        if target == pinned_branch:
            return _merge_not_reached(
                f"target branch '{target}' is the worker branch; refusing to merge it into itself",
                target_branch=target,
                worker_branch=pinned_branch,
                worker_head=pinned_head,
            )

        try:
            worker_idle = await asyncio.wait_for(
                _wait_for_merge_idle(found),
                timeout=_ops.MERGE_BUSY_WAIT_SECONDS,
            )
        except asyncio.TimeoutError:
            worker_idle = False
        if not worker_idle:
            status = found.status.value
            return _merge_not_reached(
                f"worker is {status} — turn did not finish within "
                f"{_ops.MERGE_BUSY_WAIT_SECONDS:g}s; retry after idle",
                target_branch=target, worker_branch=pinned_branch,
                worker_head=pinned_head, http_status=400,
            )

        current_row = await asyncio.to_thread(get_session, session_id)
        if (
            not current_row
            or current_row.get("status") == "archived"
            or current_row.get("name") != expected_name
            or (current_row.get("scope") or "").rstrip("/") != row_scope
            or (current_row.get("branch") or "") != row_branch
        ):
            return _merge_not_reached(
                "session identity changed while waiting to merge",
                target_branch=target, worker_branch=pinned_branch,
                worker_head=pinned_head, http_status=409,
            )

        async with AsyncExitStack() as stack:
            if found.loaded:
                await stack.enter_async_context(found._lifecycle_lock)
                if found.status.value != "idle":
                    return _merge_not_reached(
                        f"worker is {found.status.value} — wait for idle before merge",
                        target_branch=target, worker_branch=pinned_branch,
                        worker_head=pinned_head, http_status=400,
                    )
            # Личность перечитывается ЗДЕСЬ — после ожидания хода и под lifecycle-локом,
            # то есть в последний момент, когда воркер уже не может ничего дописать.
            # Пин не забывается: он уезжает в результат вместе с фактическим HEAD и классом.
            drift = await asyncio.to_thread(
                classify_head_drift, worktree_path, pinned_branch, pinned_head,
            )
            if drift["class"] == "FATAL":
                return _merge_not_reached(
                    f"worker identity drifted before merge: {drift['reason']}",
                    target_branch=target,
                    worker_branch=drift["actual_branch"] or pinned_branch,
                    worker_head=drift["actual_head"] or pinned_head,
                    http_status=409,
                )
            if req.get("expected_head") and drift["class"] != "SAME":
                return _merge_not_reached(
                    "worker HEAD changed after explicit work acceptance; inspect the new commit",
                    target_branch=target, worker_branch=pinned_branch,
                    worker_head=drift["actual_head"] or pinned_head, http_status=409,
                )
            merge_head = pinned_head if (receipt_required or req.get("expected_head")) else drift["actual_head"] or pinned_head

            finalization: dict | None = None
            if strict_task_merge:
                try:
                    finalization = await asyncio.to_thread(
                        _tm.prepare_merge_finalization,
                        scope=row_scope,
                        session_id=session_id,
                        project_id=project_id,
                        outcome=task_outcome,
                        task=primary_task_identity,
                        next_task=task_identity,
                        operation_id=operation_id,
                        explicit_task_binding=bool(req.get("task_id")),
                        contract=req.get("contract"),
                        expected_task_run_id=req.get("accepted_task_run_id"),
                    )
                except ValueError as e:
                    refused = _merge_not_reached(
                        str(e),
                        target_branch=target,
                        worker_branch=pinned_branch,
                        worker_head=merge_head,
                        http_status=409,
                    )
                    if isinstance(e, _tm.MergeContractChanged):
                        refused["code"] = "MERGE_CONTRACT_CHANGED"
                    return refused
                finalization["target_branch"] = target
                finalization["worker_head"] = merge_head
                if "goal" in req:
                    finalization["goal"] = req["goal"]

            commit_receipt = None
            if finalization is not None and receipt_required:
                def commit_receipt(merge_result: dict) -> dict:
                    return merge_receipts.record_merge_receipt(
                        operation_id, merge_result, finalization,
                    )

            def _resolve_candidate_refs(actual_refs: list[str]) -> list[str]:
                """Turn the refs found on the pinned HEAD into canonical scoped ones.

                Runs under the repository lock, on the same inspection that guards the
                emitted subject — a ref this refuses never reaches a commit.
                """
                resolution = _tm.resolve_scoped_task_identities(
                    row_scope, actual_refs, skip_unknown=True,
                )
                canonical = resolution["canonical_refs"]
                # Незнакомый `#N` в сообщении коммита — факт чужой нумерации репозитория,
                # а не ошибка: он не привязывается, но мержу не мешает (#comfy 06.09).
                unresolved = resolution.get("unresolved_refs") or []
                if unresolved:
                    finalization["unresolved_task_refs"] = list(unresolved)
                finalization["candidate_refs"] = canonical
                return canonical

            def _merge(*args, **kwargs):
                # Enter at the last pre-mutation callback under the repo lock.
                # Keep the canonical task lock through update-ref (including hooks)
                # on this same thread, without holding a SQLite transaction.
                with ExitStack() as locks:
                    drifted = False

                    def prepare(target_before: str, expected_tree: str) -> None:
                        nonlocal drifted
                        finalization["target_before"] = target_before
                        finalization["expected_tree"] = expected_tree
                        if operation_id:
                            _ops.save_prepared_finalization(operation_id, finalization)
                        locks.enter_context(_tm.active_runtime().operation())
                        try:
                            _tm.check_merge_reservation(finalization)
                            if "goal" in finalization:
                                from app import goal_merge
                                goal_merge.check_reserved(finalization)
                        except _tm.MergeContractChanged:
                            drifted = True
                            raise

                    result = merge_worktree_to_main(
                        *args, prepare=prepare if finalization is not None else None, **kwargs,
                    )
                    if drifted:
                        result["code"] = "MERGE_CONTRACT_CHANGED"
                    return result

            git_started = time.perf_counter()
            try:
                result = await asyncio.to_thread(
                    _merge,
                    worktree_path,
                    row_scope,
                    target_branch=target,
                    expected_worker_branch=pinned_branch,
                    expected_worker_head=merge_head,
                    expected_target_head=expected_target_head,
                    waive_diff_budget=bool(req.get("waive_diff_budget")),
                    waived_by=str(req.get("waived_by") or ""),
                    primary_task_ref=primary_task_ref,
                    operation_id=operation_id if finalization is not None else "",
                    resolve_refs=(
                        _resolve_candidate_refs if finalization is not None else None
                    ),
                    commit_receipt=commit_receipt,
                    acceptance_note=str(req.get("acceptance_note") or ""),
                    proof=req.get("proof"),
                )
            except Exception as e:
                git_ms = max(0, round((time.perf_counter() - git_started) * 1000))
                # Реmержа не было видно ни одной стороной: исход Git неизвестен, поэтому
                # резервация НЕ снимается — иначе задачу заберёт другой воркер, пока
                # никто не знает, коммитнулась она или нет.
                failed = {
                    **_merge_not_reached(
                        f"merge execution failed: {type(e).__name__}: {e}",
                        target_branch=target,
                        worker_branch=pinned_branch,
                        worker_head=pinned_head,
                        http_status=500,
                    ),
                    "state": "partial",
                    "commit_point": "unknown",
                }
                failed["phase_durations_ms"] = {"git": git_ms}
                return failed

            git_ms = max(0, round((time.perf_counter() - git_started) * 1000))
            if isinstance(result, dict):
                result.setdefault("phase_durations_ms", {})["git"] = git_ms

            if (
                isinstance(result, dict)
                and result.get("ok")
                and result.get("target_before")
                and result.get("target_before") == result.get("target_after")
                and int(result.get("commits_merged") or 0) == 0
            ):
                result.update(
                    ok=False,
                    state="failed",
                    commit_point="not_reached",
                    code="NO_COMMITS_MERGED",
                    error="merge produced no new commits",
                )

            if isinstance(result, dict):
                result["head_drift"] = drift["class"]
                result["worker_head_pinned"] = pinned_head
                if strict_task_merge:
                    result["task_outcome"] = task_outcome
                    result["primary_task"] = primary_task_identity
            if not result.get("ok"):
                if finalization is not None and result.get("commit_point") in {
                    "not_reached", "rolled_back",
                }:
                    # Git до commit point не дошёл — доказано самим git'ом, поэтому
                    # резервацию можно снять и задача снова доступна для spawn/send.
                    await asyncio.to_thread(_tm.release_merge_finalization, finalization)
                return result

            finalization_started = time.perf_counter()
            merged_commits = result.pop("merged_commits", {})
            if finalization is not None:
                finalized = await _finalize_committed_merge(
                    result=result,
                    finalization=finalization,
                    found=found,
                    operation_id=operation_id,
                    row_scope=row_scope,
                    merged_commits=merged_commits,
                )
                finalized.setdefault("phase_durations_ms", {})[
                    "finalization"
                ] = max(0, round((time.perf_counter() - finalization_started) * 1000))
                return finalized

            link_results = {}
            for task_ref, commits in merged_commits.items():
                if not project_id:
                    link_results[task_ref] = {
                        "ok": False,
                        "added": 0,
                        "error": f"scope '{row_scope}' has no task project",
                    }
                    continue
                try:
                    link_results[task_ref] = await asyncio.to_thread(
                        _tm.link_commits_to_task,
                        task_ref,
                        commits,
                        project_id,
                    )
                except Exception as link_err:
                    logger.error("Failed to link commits to %s: %s", task_ref, link_err)
                    detail = str(link_err) or type(link_err).__name__
                    link_results[task_ref] = {
                        "ok": False,
                        "added": 0,
                        "error": detail,
                    }
            if link_results:
                result["linked_tasks"] = link_results

            merged_branch = (
                result.get("branch") or getattr(found, "branch", "") or ""
            )
            # Старый MCP не умеет сказать, закончена задача или продолжается, поэтому
            # закрыть её он не может НИКОГДА — он деградирует ровно в сегодняшнее «статус
            # не тронут», но с сохранённой привязкой, чтобы работа не потеряла воркера.
            legacy_task_id = "" if next_task_id else str(row.get("task_id") or "")
            if legacy_task_id:
                result.setdefault("warnings", []).append(
                    _legacy_merge_continue_warning(
                        found.name, legacy_task_id, target,
                    )
                )
            lifecycle_status = await _persist_lifecycle_quarantine(
                found,
                branch=merged_branch,
                base_branch=target,
                task_id=legacy_task_id,
            )
            result["lifecycle_status"] = lifecycle_status
            if not lifecycle_status["ok"]:
                detail = lifecycle_status["error"]
                if task_identity:
                    result["switch"] = {
                        "ok": False,
                        "error": f"switch skipped: post-merge quarantine persistence failed: {detail}",
                    }
                    result["task_status"] = {
                        "ok": False,
                        "error": "task not updated because switch was skipped",
                    }
                result.setdefault("phase_durations_ms", {})[
                    "finalization"
                ] = max(0, round((time.perf_counter() - finalization_started) * 1000))
                return result


            if task_identity:
                par = public_task_ref(task_identity)
                new_branch = f"task-{par}/{expected_name}"
                try:
                    switch_result = await asyncio.to_thread(
                        switch_worktree_branch,
                        worktree_path,
                        new_branch,
                        target,
                        force=True,
                    )
                except Exception as switch_error:
                    detail = err_text(switch_error)
                    switch_result = {
                        "ok": False,
                        "state": "failed",
                        "error": f"branch switch failed: {detail}",
                    }
                if switch_result.get("ok"):
                    switched_branch = switch_result.get("branch", new_branch)
                    try:
                        await manager.transition_lifecycle(
                            found,
                            branch=switched_branch,
                            base_branch=target,
                            task_id=par,
                            needs_switch=False,
                            owned_dirs=[] if str(par) != prior_task_id else None,
                        )
                    except Exception as persist_error:
                        detail = err_text(persist_error)
                        switch_result = {
                            **switch_result,
                            "ok": False,
                            "state": "persistence_failed",
                            "error": (
                                f"branch switched to {switched_branch}, but lifecycle "
                                f"persistence failed: {detail}"
                            ),
                        }
                        quarantine_status = await _persist_lifecycle_quarantine(
                            found,
                            branch=switched_branch,
                            base_branch=target,
                        )
                        result["lifecycle_status"] = quarantine_status
                        if not quarantine_status["ok"]:
                            switch_result["persistence_error"] = (
                                quarantine_status["error"]
                            )
                        result["task_status"] = {
                            "ok": False,
                            "error": "task not updated because switched lifecycle was not persisted",
                        }
                        result["switch"] = switch_result
                        return result
                    try:
                        task_status = await asyncio.to_thread(
                            _tm.api_update_task_if_current,
                            task_identity,
                            status="in_progress",
                        )
                    except Exception as task_error:
                        detail = err_text(task_error)
                        task_status = {"ok": False, "error": detail}
                    if not task_status.get("ok"):
                        quarantine_status = await _persist_lifecycle_quarantine(
                            found,
                            branch=switched_branch,
                            base_branch=target,
                        )
                        result["lifecycle_status"] = quarantine_status
                        task_status["quarantined"] = quarantine_status["ok"]
                        if not quarantine_status["ok"]:
                            task_status["quarantine_error"] = (
                                quarantine_status["error"]
                            )
                    result["task_status"] = task_status
                else:
                    result["task_status"] = {
                        "ok": False,
                        "error": "task not updated because branch switch failed",
                    }
                    if switch_result.get("state") == "rollback_failed":
                        quarantine_status = await _persist_lifecycle_quarantine(
                            found,
                            branch=(
                                switch_result.get("actual_branch")
                                or getattr(found, "branch", "")
                                or ""
                            ),
                            base_branch=target,
                        )
                        result["lifecycle_status"] = quarantine_status
                        if not quarantine_status["ok"]:
                            switch_result["persistence_error"] = (
                                quarantine_status["error"]
                            )
                result["switch"] = switch_result
            result.setdefault("phase_durations_ms", {})[
                "finalization"
            ] = max(0, round((time.perf_counter() - finalization_started) * 1000))
            return result


async def _promote_current_work_for_task(
    *,
    found,
    task_identity: dict,
    par: str,
    scope: str,
    worktree_path: str,
    new_branch: str,
    from_ref: str,
    requested_owned_dirs: list[str] | None,
    previous_branch: str,
    previous_base_branch: str,
    previous_owned_dirs: list[str],
    waited_seconds: float,
):
    from app import tm as _tm
    from app.workspace import (
        inspect_worktree_identity,
        promote_worktree_branch,
        rollback_promoted_worktree_branch,
    )

    durable = await asyncio.to_thread(get_session_row, found.id)
    if not durable or durable.get("status") == "archived":
        return JSONResponse({"error": "session is not available for promotion"}, status_code=409)
    if durable.get("status") != "idle":
        return JSONResponse({"error": "worker must be idle for promotion"}, status_code=409)
    durable_branch = str(durable.get("branch") or "")
    if str(durable.get("task_id") or ""):
        return JSONResponse({"error": "session is already bound to a task"}, status_code=409)
    if bool(durable.get("needs_switch")):
        return JSONResponse(
            {"error": "normal completed session cannot promote its previous branch"},
            status_code=409,
        )
    if durable_branch != previous_branch or str(getattr(found, "branch", "") or "") != previous_branch:
        return JSONResponse({"error": "session branch changed before promotion"}, status_code=409)
    try:
        actual_branch, worker_head = await asyncio.to_thread(
            inspect_worktree_identity, worktree_path,
        )
    except RuntimeError as error:
        return JSONResponse({"error": str(error)}, status_code=409)
    if actual_branch != durable_branch:
        return JSONResponse(
            {"error": f"durable branch {durable_branch} disagrees with Git branch {actual_branch}"},
            status_code=409,
        )
    try:
        await asyncio.to_thread(
            _tm.validate_task_promotion_target,
            task_identity,
            scope=scope,
            session_id=found.id,
            expected_branch=durable_branch,
        )
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=409)

    latest = await asyncio.to_thread(get_session_row, found.id)
    if (
        not latest
        or latest.get("status") != "idle"
        or str(latest.get("task_id") or "")
        or bool(latest.get("needs_switch"))
        or str(latest.get("branch") or "") != durable_branch
        or str(latest.get("scope") or "").rstrip("/") != scope.rstrip("/")
    ):
        return JSONResponse(
            {"error": "session lifecycle changed before promotion"}, status_code=409,
        )

    promotion = await asyncio.to_thread(
        promote_worktree_branch,
        worktree_path,
        new_branch,
        from_ref=from_ref,
        expected_branch=durable_branch,
        expected_head=worker_head,
    )
    promotion["waited_seconds"] = round(waited_seconds, 2)
    if not promotion.get("ok"):
        if promotion.get("state") == "rollback_failed":
            promotion["lifecycle_status"] = await _persist_lifecycle_quarantine(
                found,
                branch=str(promotion.get("branch") or durable_branch),
                base_branch=from_ref,
                task_id=par,
                needs_switch=True,
            )
        return promotion

    try:
        await manager.transition_lifecycle(
            found,
            branch=new_branch,
            base_branch=from_ref,
            task_id=par,
            needs_switch=True,
            owned_dirs=requested_owned_dirs,
        )
    except Exception as error:
        rollback = await asyncio.to_thread(
            rollback_promoted_worktree_branch,
            worktree_path,
            promoted_branch=new_branch,
            previous_branch=durable_branch,
            expected_head=worker_head,
        )
        if not rollback.get("ok"):
            quarantine = await _persist_lifecycle_quarantine(
                found, branch=rollback.get("branch") or new_branch,
                base_branch=from_ref, task_id=par, needs_switch=True,
            )
            return {
                **promotion,
                "ok": False,
                "state": "rollback_failed",
                "error": f"promotion persistence failed: {err_text(error)}; {rollback.get('error', '')}",
                "rollback": rollback,
                "lifecycle_status": quarantine,
            }
        return {
            **promotion,
            "ok": False,
            "state": "promotion_persistence_failed",
            "branch": rollback["branch"],
            "head": rollback["head"],
            "error": f"promotion persistence failed: {err_text(error)}",
            "rollback": rollback,
        }

    task_status = None
    task_error = None
    try:
        task_status = await asyncio.to_thread(
            _tm.api_update_task_if_current,
            task_identity,
            status="in_progress",
            expected_status="new",
            require_unreserved=True,
        )
    except Exception as error:
        task_error = error

    partial = task_error is not None
    complete = bool(task_error is None and task_status and task_status.get('ok'))
    if not complete and partial:
        message = err_text(task_error) if task_error is not None else str(
            (task_status or {}).get("error") or "task binding is partial"
        )
        return {
            **promotion,
            "ok": False,
            "state": (
                "promotion_binding_unknown" if task_error is not None
                else "promotion_binding_partial"
            ),
            "error": message,
            "task_status": task_status or {"ok": False, "error": message},
            "lifecycle_status": {"ok": True, "quarantined": True},
        }
    if not complete:
        rollback = await asyncio.to_thread(
            rollback_promoted_worktree_branch,
            worktree_path,
            promoted_branch=new_branch,
            previous_branch=durable_branch,
            expected_head=worker_head,
        )
        message = str((task_status or {}).get("error") or "task binding was rejected")
        if rollback.get("ok"):
            try:
                await manager.transition_lifecycle(
                    found,
                    branch=durable_branch,
                    base_branch=previous_base_branch,
                    task_id="",
                    needs_switch=False,
                    owned_dirs=previous_owned_dirs,
                )
            except Exception as restore_error:
                quarantine = await _persist_lifecycle_quarantine(
                    found, branch=durable_branch, base_branch=previous_base_branch,
                    task_id=par, needs_switch=True,
                )
                return {
                    **promotion,
                    "ok": False,
                    "state": "rollback_failed",
                    "branch": durable_branch,
                    "head": worker_head,
                    "error": f"{message}; lifecycle restore failed: {err_text(restore_error)}",
                    "rollback": rollback,
                    "lifecycle_status": quarantine,
                }
            return {
                **promotion,
                "ok": False,
                "state": "promotion_binding_failed",
                "branch": durable_branch,
                "head": worker_head,
                "error": message,
                "rollback": rollback,
                "task_status": task_status,
            }
        quarantine = await _persist_lifecycle_quarantine(
            found,
            branch=str(rollback.get("branch") or new_branch),
            base_branch=from_ref,
            task_id=par,
            needs_switch=True,
        )
        return {
            **promotion,
            "ok": False,
            "state": "rollback_failed",
            "error": f"{message}; {rollback.get('error', '')}",
            "rollback": rollback,
            "task_status": task_status,
            "lifecycle_status": quarantine,
        }

    try:
        await manager.transition_lifecycle(
            found,
            branch=new_branch,
            base_branch=from_ref,
            task_id=par,
            needs_switch=False,
            owned_dirs=requested_owned_dirs,
        )
    except Exception as error:
        quarantine = await _persist_lifecycle_quarantine(
            found, branch=new_branch, base_branch=from_ref,
            task_id=par, needs_switch=True,
        )
        return {
            **promotion,
            "ok": False,
            "state": "promotion_binding_partial",
            "error": f"task bound but lifecycle finalization failed: {err_text(error)}",
            "task_status": task_status,
            "lifecycle_status": quarantine,
        }
    return {**promotion, "task_status": task_status}


class BindTaskRequest(BaseModel):
    scope: str
    task_id: str = Field(min_length=1)


@router.post("/api/sessions/{name}/bind-task")
async def bind_worker_task(name: str, req: BindTaskRequest, request: Request):
    """Assign existing work without switching branches or interrupting a turn."""
    from app import tm as _tm
    from app.workspace import _parse_merged_commits, inspect_worktree_identity

    caller = _verified_mcp_session(request)
    if not caller or caller["scope"].rstrip("/") != req.scope.rstrip("/"):
        return JSONResponse({"error": "a same-scope MCP parent proof is required"}, status_code=403)
    durable = await asyncio.to_thread(get_session_by_name, name, req.scope)
    if not durable or durable.get("status") == "archived":
        return JSONResponse({"error": "worker not found in scope"}, status_code=404)
    if durable.get("parent_name") != caller["name"]:
        return JSONResponse({"error": "only the durable parent may assign a task"}, status_code=403)
    async with manager.get_session_lock(durable["id"]):
        try:
            branch, head = await asyncio.to_thread(
                inspect_worktree_identity, durable["worktree_path"],
            )
            identity = await asyncio.to_thread(
                _tm.resolve_scoped_task_identity, req.scope, req.task_id,
            )
            par = public_task_ref(identity)
            commits = await asyncio.to_thread(
                _parse_merged_commits, durable["worktree_path"],
                durable.get("base_branch") or "main", head, strict=True,
            )
            live = manager.sessions.get(durable["id"])
            if live is not None:
                while live._persist_task and not live._persist_task.done():
                    await live._drain_persist()
            # Task-store locks and projection refresh must not block the event loop.
            # Update the live copy immediately when the transaction returns.
            task = await asyncio.to_thread(
                _tm.bind_task_to_session, req.scope, durable["id"], par,
                expected_parent=caller["name"], current_branch=branch,
                commits=commits.get(par, []),
            )
            if live is not None:
                live.task_id = par
        except (ValueError, RuntimeError, OSError) as error:
            return JSONResponse({"error": str(error)}, status_code=409)
        return {"ok": True, "task": task, "branch": branch, "head": head}


@router.post("/api/sessions/{name}/switch-branch")
async def switch_branch(name: str, req: dict):
    from app.workspace import inspect_worktree_identity, switch_worktree_branch
    from app import tm as _tm
    scope = req.get("scope", "")
    task_id = req.get("task_id", "")
    force = req.get("force", False)
    promote_current = req.get("promote_current", False)
    complete_previous = req.get("complete_previous", False)
    acceptance_note = req.get("acceptance_note", "")
    if not task_id:
        return JSONResponse({"error": "task_id required"}, status_code=400)
    if not isinstance(force, bool):
        return JSONResponse({"error": "force must be a boolean"}, status_code=400)
    if not isinstance(promote_current, bool):
        return JSONResponse({"error": "promote_current must be a boolean"}, status_code=400)
    if not isinstance(complete_previous, bool):
        return JSONResponse({"error": "complete_previous must be a boolean"}, status_code=400)
    if not isinstance(acceptance_note, str):
        return JSONResponse({"error": "acceptance_note must be a string"}, status_code=400)
    acceptance_note = acceptance_note.strip()
    if promote_current and force:
        return JSONResponse(
            {"error": "promote_current cannot be combined with force"}, status_code=400,
        )
    if complete_previous and (promote_current or force):
        return JSONResponse(
            {"error": "complete_previous cannot be combined with promote_current or force"},
            status_code=400,
        )
    if complete_previous and not acceptance_note:
        return JSONResponse(
            {"error": "complete_previous requires an acceptance_note: why the previous task is done"},
            status_code=400,
        )
    found = manager.get_by_name(name, scope)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    scope = (getattr(found, "scope", "") or scope).rstrip("/")
    try:
        task_identity = await asyncio.to_thread(
            _tm.resolve_scoped_task_identity, scope, task_id,
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    par = public_task_ref(task_identity)
    new_task = str(getattr(found, "task_id", "") or "") != par
    requested_owned_dirs = None
    if new_task:
        raw_owned_dirs = req.get("owned_dirs", [])
        if raw_owned_dirs is None:
            raw_owned_dirs = []
        if not isinstance(raw_owned_dirs, list):
            return JSONResponse({"error": "owned_dirs must be a JSON array"}, status_code=400)
        try:
            requested_owned_dirs = manager.validate_owned_dirs_transition(
                found, raw_owned_dirs,
            )
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=409)
    worktree_path = found.worktree_path
    session_id = found.id
    previous_branch = getattr(found, "branch", "") or ""
    previous_base_branch = getattr(found, "base_branch", "") or ""
    previous_task_id = str(getattr(found, "task_id", "") or "")
    previous_needs_switch = bool(getattr(found, "needs_switch", False))
    previous_owned_dirs = list(getattr(found, "owned_dirs", []) or [])
    if not worktree_path:
        return JSONResponse({"error": "session has no worktree"}, status_code=400)
    if complete_previous and not (new_task and previous_task_id):
        return JSONResponse(
            {"error": "complete_previous needs a bound previous task and a different task_id"},
            status_code=400,
        )
    new_branch = f"task-{par}/{name}"
    try:
        from_ref = _session_base_branch(found, req.get("from_ref", ""))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    from app.manager import LockBusy, wait_for_session_lock

    try:
        # Уступает явный switch, а не доставка: доставка уже в полёте и откату не подлежит,
        # switch повторяется дёшево. Уступка при этом ГРОМКАЯ — в этом весь смысл (#27).
        async with wait_for_session_lock(
            manager.get_session_lock(session_id),
            what="switch_worker_branch", worker=name,
        ) as waited_seconds:
            if not await _wait_for_merge_idle(found):
                return JSONResponse(
                    {"error": f"worker is {found.status.value} — wait for idle before switch"},
                    status_code=400,
                )
            async with AsyncExitStack() as stack:
                if found.loaded:
                    await stack.enter_async_context(found._lifecycle_lock)
                    if found.status.value != "idle":
                        return JSONResponse(
                            {
                                "error": (
                                    f"worker is {found.status.value} — "
                                    "wait for idle before switch"
                                )
                            },
                            status_code=400,
                        )
                if promote_current:
                    return await _promote_current_work_for_task(
                        found=found,
                        task_identity=task_identity,
                        par=par,
                        scope=scope,
                        worktree_path=worktree_path,
                        new_branch=new_branch,
                        from_ref=from_ref,
                        requested_owned_dirs=requested_owned_dirs,
                        previous_branch=previous_branch,
                        previous_base_branch=previous_base_branch,
                        previous_owned_dirs=previous_owned_dirs,
                        waited_seconds=waited_seconds,
                    )
                if not new_task and previous_branch == new_branch:
                    if not previous_needs_switch:
                        try:
                            binding = await asyncio.to_thread(
                                _tm.ensure_task_run_for_current_binding,
                                scope, session_id, task_identity,
                            )
                        except Exception as binding_error:
                            return JSONResponse(
                                {
                                    "error": (
                                        "task binding could not be resumed safely: "
                                        f"{err_text(binding_error)}"
                                    )
                                },
                                status_code=409,
                            )
                        return {
                            "ok": True,
                            "state": (
                                "task_run_reopened"
                                if binding["task_run_reopened"] else "already_current"
                            ),
                            "branch": previous_branch,
                            "waited_seconds": round(waited_seconds, 2),
                            "message": (
                                "task run reopened for the existing task/branch binding"
                                if binding["task_run_reopened"] else
                                "task/branch binding is already healthy; no changes made"
                            ),
                        }
                    try:
                        actual_branch, actual_head = await asyncio.to_thread(
                            inspect_worktree_identity, worktree_path,
                        )
                    except Exception as inspect_error:
                        return JSONResponse(
                            {
                                "error": (
                                    "lifecycle repair refused: actual Git identity is "
                                    f"unavailable: {err_text(inspect_error)}"
                                )
                            },
                            status_code=409,
                        )
                    if actual_branch != new_branch:
                        return JSONResponse(
                            {
                                "error": (
                                    f"lifecycle repair refused: durable branch {new_branch} "
                                    f"does not match actual branch {actual_branch or '<detached>'} "
                                    f"at {actual_head or '<unknown>'}"
                                )
                            },
                            status_code=409,
                        )
                    try:
                        binding = await asyncio.to_thread(
                            _tm.validate_task_binding_repair, scope, session_id, par,
                        )
                        await manager.transition_lifecycle(
                            found,
                            branch=previous_branch,
                            base_branch=previous_base_branch,
                            task_id=par,
                            needs_switch=False,
                        )
                    except Exception as repair_error:
                        return JSONResponse(
                            {
                                "error": (
                                    "lifecycle repair failed without changing the binding: "
                                    f"{err_text(repair_error)}"
                                )
                            },
                            status_code=409,
                        )
                    return {
                        "ok": True,
                        "state": "lifecycle_repaired",
                        "branch": previous_branch,
                        "task_status": binding,
                        "waited_seconds": round(waited_seconds, 2),
                        "message": "task/branch binding repaired",
                    }
                # Прежний прогон выпускается вместе с назначением новой задачи. Force явно
                # разрешает отказаться от закоммиченной работы; git по-прежнему отказывает на
                # незакоммиченных файлах до того, как task-store меняет привязку.
                release_previous = None
                held_work = {"reason": "", "head": ""}
                if new_task and previous_task_id:
                    held_work = await asyncio.to_thread(
                        _unlanded_work, found, worktree_path,
                    )
                    if not held_work["reason"] or force:
                        release_previous = {
                            "session_id": session_id,
                            "done_note": acceptance_note if complete_previous else "",
                            "worker_head": held_work["head"],
                        }
                    elif complete_previous:
                        return JSONResponse(
                            {
                                "error": (
                                    f"cannot close task {previous_task_id} as done: "
                                    f"{held_work['reason']}; merge or discard that work first"
                                ),
                                "waited_seconds": round(waited_seconds, 2),
                            },
                            status_code=409,
                        )
                try:
                    verdict = await asyncio.to_thread(
                        _existing_branch_verdict, worktree_path, new_branch,
                        found.scope or scope, force,
                    )
                    if verdict.get("error"):
                        return JSONResponse(
                            {**verdict, "waited_seconds": round(waited_seconds, 2)},
                            status_code=409,
                        )
                    result = await asyncio.to_thread(
                        switch_worktree_branch,
                        worktree_path,
                        new_branch,
                        from_ref=from_ref,
                        force=force or verdict["discard_current"],
                        recreate_from_base=verdict["recreate_from_base"],
                    )
                    # Ставится СРАЗУ, до ветвлений: ожидание должно быть видно и в успехе,
                    # и в любом отказе — иначе поле окажется ровно там, где не нужно.
                    result["waited_seconds"] = round(waited_seconds, 2)
                    if result.get("ok"):
                        switched_branch = result.get("branch", new_branch)
                        try:
                            await manager.transition_lifecycle(
                                found,
                                branch=switched_branch,
                                base_branch=from_ref,
                                task_id=par,
                                needs_switch=False,
                                owned_dirs=requested_owned_dirs,
                            )
                        except Exception as persist_error:
                            detail = err_text(persist_error)
                            result = {
                                **result,
                                "ok": False,
                                "state": "persistence_failed",
                                "error": (
                                    f"branch switched to {switched_branch}, but lifecycle "
                                    f"persistence failed: {detail}"
                                ),
                            }
                            quarantine_status = await _persist_lifecycle_quarantine(
                                found,
                                branch=switched_branch,
                                base_branch=from_ref,
                            )
                            if not quarantine_status["ok"]:
                                result["persistence_error"] = quarantine_status["error"]
                            result["task_status"] = {
                                "ok": False,
                                "error": "task not updated because switched lifecycle was not persisted",
                            }
                            return result
                        task_assignment_raised = False
                        try:
                            result["task_status"] = await asyncio.to_thread(
                                _tm.api_update_task_if_current,
                                task_identity,
                                status="in_progress",
                                release_previous=release_previous,
                            )
                        except Exception as task_error:
                            task_assignment_raised = True
                            detail = err_text(task_error)
                            if (
                                release_previous is None
                                and previous_task_id
                                and "open task run" in detail
                            ):
                                detail += (
                                    f"; worker still holds task {previous_task_id}: "
                                    f"{held_work['reason']} — merge or discard that work first"
                                )
                            result["task_status"] = {"ok": False, "error": detail}
                        if not result["task_status"].get("ok"):
                            if task_assignment_raised and previous_branch:
                                try:
                                    rollback = await asyncio.to_thread(
                                        switch_worktree_branch,
                                        worktree_path,
                                        previous_branch,
                                        from_ref=previous_branch,
                                        force=True,
                                    )
                                except Exception as rollback_error:
                                    rollback = {
                                        "ok": False,
                                        "error": f"branch rollback failed: {err_text(rollback_error)}",
                                    }
                                if rollback.get("ok"):
                                    try:
                                        await manager.transition_lifecycle(
                                            found,
                                            branch=previous_branch,
                                            base_branch=previous_base_branch,
                                            task_id=previous_task_id,
                                            needs_switch=previous_needs_switch,
                                            owned_dirs=previous_owned_dirs,
                                        )
                                    except Exception as restore_error:
                                        rollback = {
                                            **rollback,
                                            "ok": False,
                                            "error": (
                                                "branch rolled back but lifecycle restore failed: "
                                                f"{err_text(restore_error)}"
                                            ),
                                        }
                                if rollback.get("ok"):
                                    result.update(
                                        ok=False,
                                        state="task_assignment_failed",
                                        error=(
                                            "branch switch rolled back after task assignment failed: "
                                            f"{result['task_status']['error']}"
                                        ),
                                        rollback=rollback,
                                    )
                                    return result
                            quarantine_status = await _persist_lifecycle_quarantine(
                                found,
                                branch=switched_branch,
                                base_branch=from_ref,
                            )
                            result["task_status"]["quarantined"] = (
                                quarantine_status["ok"]
                            )
                            if not quarantine_status["ok"]:
                                result["task_status"]["quarantine_error"] = (
                                    quarantine_status["error"]
                                )
                            result.update(
                                ok=False,
                                state="task_assignment_failed",
                                error=(
                                    "branch switched, but task assignment failed: "
                                    f"{result['task_status']['error']}"
                                ),
                            )
                    elif result.get("state") == "rollback_failed":
                        quarantine_status = await _persist_lifecycle_quarantine(
                            found,
                            branch=result.get("actual_branch") or getattr(found, "branch", "") or "",
                            base_branch=from_ref,
                        )
                        if not quarantine_status["ok"]:
                            result["persistence_error"] = quarantine_status["error"]
                    else:
                        # Failed/rolled-back Git leaves the previous lifecycle and
                        # ownership untouched. A rollback failure is quarantined above.
                        pass
                    return result
                except Exception as e:
                    return JSONResponse({"error": str(e)}, status_code=500)
    except LockBusy as busy:
        return JSONResponse(
            {"error": str(busy), "waited_seconds": round(busy.waited, 1)},
            status_code=409,
        )


@router.get("/api/sessions/{name}/wip")
async def session_wip(name: str, scope: str = "", base_ref: str = "", request: Request = None):
    found = manager.get_by_name(name, scope)
    if _wrong_workflow_target(request, found.id if found else None):
        return JSONResponse({"error": "workflow target changed"}, status_code=403)
    if not found:
        return JSONResponse({"error": "not found"}, status_code=404)
    worktree_path = found.worktree_path
    if not worktree_path:
        return JSONResponse({"error": "session has no worktree"}, status_code=400)
    d = found.to_dict()
    status = d.get("status", "unknown")
    lifecycle = manager.lifecycle_quarantine(found)
    if lifecycle:
        status = "quarantined"

    def inspect():
        from app.workspace import branch_wip_status, wip_git_budget, wip_readiness
        from app.work_review import assignment, summarize_review
        target = base_ref or getattr(found, "base_branch", "")
        with wip_git_budget():
            try:
                if Path(worktree_path).exists() or Path(worktree_path).is_symlink():
                    bounded_git_env(worktree_path)
                result = branch_wip_status(worktree_path, base_ref=target)
                target = result.get("base_ref", target)
            except WorktreeRemovalError as error:
                # Do not let readiness or review rediscover HEAD in the parent.
                return {"error": str(error), "worker_head": None, "readiness": {
                    "worker_head": None, "target_head": None, "worker_dirty": None,
                    "target_dirty": None, "target_unrelated_dirty_count": None,
                    "worker_status": status, "recovery_codes": ["RECHECK_WIP"],
                }}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                result = {"error": str(error)}
            readiness = wip_readiness(worktree_path, target, status, result)
            head = readiness["worker_head"]
            result.update(readiness=readiness, worker_head=head)
            session_id = str(d.get("id") or "")
            task_id = str(d.get("task_id") or "")
            if head and assignment(scope, session_id, task_id) is not None:
                result["review"] = summarize_review(
                    scope=scope, session_id=session_id, task_id=task_id,
                    worktree=worktree_path, worker_head=head,
                )
        return result

    try:
        result = await asyncio.wait_for(asyncio.to_thread(inspect), timeout=25)
        result.update(context_pct=d.get("context_pct", 0), context_known=d.get("context_known", True), status=status)
        if _workflow(request):
            from app.workflow_runs import restart_pending
            result["restart_pending"] = restart_pending(found.id)
        if lifecycle:
            result["lifecycle_status"] = lifecycle
        return result
    except Exception as error:
        timed_out = isinstance(error, TimeoutError)
        return JSONResponse({
            "error": "WIP inspection timed out" if timed_out else str(error),
            "worker_head": None,
            "readiness": {
                "worker_head": None, "target_head": None, "worker_dirty": None,
                "target_dirty": None, "worker_status": status, "recovery_codes": ["RECHECK_WIP"],
            },
        }, status_code=503 if timed_out else 500)


@router.post("/api/sessions/check-conflict")
async def check_conflict_endpoint(req: dict):
    from app.workspace import simulate_conflict
    scope = req.get("scope", "")
    name_a = req.get("worker_a", "")
    name_b = req.get("worker_b", "")
    a = manager.get_by_name(name_a, scope)
    b = manager.get_by_name(name_b, scope)
    if not a or not b:
        missing = name_a if not a else name_b
        return JSONResponse({"error": f"worker '{missing}' not found"}, status_code=404)
    wt_a = a.worktree_path
    branch_a = a.branch
    branch_b = b.branch
    if not wt_a or not branch_a or not branch_b:
        return JSONResponse({"error": "both workers must have a worktree and branch"}, status_code=400)
    try:
        return simulate_conflict(wt_a, branch_a, branch_b)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/sessions/{name}/progress")
async def update_progress(name: str, req: dict):
    scope = req.get("scope", "")
    pct = max(0, min(100, int(req.get("percent", 0))))
    status_text = str(req.get("status", ""))
    session = manager.get_by_name(name, scope)
    if not session or not session.loaded:
        # progress is live-only: detached sessions 404 (write would flip legacy 404→200)
        session = next((s for s in manager.sessions.values() if s.name == name), None)
    if not session:
        return JSONResponse({"error": "not found"}, status_code=404)
    session.progress_pct = pct
    session.progress_status = status_text
    session._persist()
    return {"ok": True}
