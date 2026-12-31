"""Task Manager API routes."""

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import tm as _tm
from app.completion_validation import CompletionValidationError, REVISION_PATTERN
from app.project_catalog import CatalogError, catalog, catalog_problems, own_catalog

router = APIRouter(prefix="/api/tm", tags=["task-manager"])


@router.get("/projects")
async def tm_projects(scope: str = ""):
    """Каталог проектов для фильтра.

    V-621: с `scope` — только собственный каталог этого оркестратора (файл его
    `<scope>/.orchestra/projects.yaml`), чужие теги в чипах не появляются. Без
    `scope` — прежний слитый вид, для админского/внутреннего использования."""
    try:
        parsed = own_catalog(scope) if scope else catalog()
    except CatalogError as error:
        return JSONResponse({"error": str(error)}, status_code=500)
    return {
        "projects": [
            {"tag": project.tag, "name": project.name, "scope": project.scope,
             "archived": project.archived, "namespaces": list(project.namespaces)}
            for project in parsed.projects
        ],
        "catalog_problems": catalog_problems(),
    }


class GoalFields(BaseModel):
    accept_criterion: str = ""
    accept_command: str = ""
    accept_env: str = ""

    def goal_fields(self) -> dict:
        return {key: getattr(self, key) for key in GoalFields.model_fields if getattr(self, key)}


class TmTaskCreate(GoalFields):
    title: str
    project: str = ""
    price: int = 0
    description: str = ""
    assignee: str = ""
    status: str = "new"
    scope: str = ""
    priority: int = 2
    acceptance_command: str = ""
    acceptance_manifest: list[str] = Field(default_factory=list)
    acceptance_required: bool = False


class TmTaskUpdate(GoalFields):
    accept_action: str = ""
    expected_revision: str = ""
    rebase_base: str = ""
    title: str | None = None
    description: str | None = None
    price: int | None = None
    status: str | None = None
    assignee: str | None = None
    priority: int | None = None
    tags: list[str] | None = None
    acceptance_command: str | None = None
    acceptance_manifest: list[str] | None = None
    acceptance_required: bool | None = None
    clear_acceptance_command: bool = False
    clear_acceptance_oracle: bool = False


def _resolve_scope_project_id(scope: str) -> str:
    with _tm._conn() as conn:
        p = _tm.get_project_by_scope(conn, scope)
        return p["id"] if p else ""


def _resolve_task_project_id(project: str, scope: str) -> str:
    if project:
        with _tm._conn() as conn:
            resolved = _tm.resolve_project_selector(conn, project)
        if not resolved:
            raise ValueError(f"project '{project}' not found")
        return resolved["id"]
    if not scope:
        raise ValueError("explicit project or mapped scope is required")
    resolved = _resolve_scope_project_id(scope)
    if not resolved:
        raise ValueError(f"scope '{scope}' has no task project")
    return resolved


def _acceptance_actor(request: Request) -> tuple[dict, str]:
    session_id = request.headers.get("x-orchestra-session-id", "").strip()
    if not session_id:
        raise ValueError("acceptance oracle caller has no session identity")
    from app.db import get_session

    caller = get_session(session_id)
    caller_scope = str((caller or {}).get("scope") or "").strip()
    if not caller_scope:
        raise ValueError("acceptance oracle caller has no project scope")
    actor = {
        "session_id": session_id,
        "name": str((caller or {}).get("name") or "").strip(),
        "role": str((caller or {}).get("role") or "").strip(),
        "scope": caller_scope,
    }
    return actor, caller_scope


def _agent_completion(request: Request, status: str | None) -> bool:
    """Keep dashboard edits intact. Agent completion must have an acceptance receipt."""
    if status not in {"done", "paid"}:
        return False
    from app.auth import check_internal_token, validate_session
    from app.mcp_proof import PROOF_HEADER

    agent = ("x-orchestra-session-id" in request.headers or PROOF_HEADER in request.headers
             or check_internal_token(request.headers.get("authorization", "")))
    return agent and not validate_session(request.cookies.get("session", ""))


class TaskCompletionRequest(BaseModel, extra="forbid"):
    outcome: str
    evidence_id: str = Field(min_length=1, max_length=256)
    request_key: str = Field(min_length=1, max_length=128)
    expected_revision: str | None = Field(default=None, pattern=REVISION_PATTERN)


@router.post("/tasks/{task_id}/complete")
async def tm_complete_task(task_id: str, req: TaskCompletionRequest, request: Request):
    from app.auth import check_internal_token
    from app.mcp_proof import PROOF_HEADER, check_mcp_proof
    from app.task_completion import CompletionConflict, complete_task
    from app.task_store import TaskConflict

    actor_id = request.headers.get("x-orchestra-session-id", "").strip()
    if (not check_internal_token(request.headers.get("authorization", ""))
            or not check_mcp_proof(actor_id, request.headers.get(PROOF_HEADER, ""))):
        return JSONResponse({"error": "parent MCP authentication required"}, status_code=403)
    if request.headers.get("idempotency-key", req.request_key) != req.request_key:
        return JSONResponse({"error": "conflicting request keys"}, status_code=400)
    try:
        return await asyncio.to_thread(
            complete_task, task_id, req.outcome, req.evidence_id, req.request_key, actor_id=actor_id,
            expected_revision=req.expected_revision,
        )
    except PermissionError:
        return JSONResponse({"error": "unauthorized task completion"}, status_code=403)
    except CompletionConflict as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except TaskConflict:
        return JSONResponse({"error": "task storage conflict, retry with the same key"}, status_code=409)
    except CompletionValidationError as exc:
        return JSONResponse({"code": exc.code, "error": str(exc)}, status_code=400)
    except ValueError:
        return JSONResponse({"error": "invalid task completion request"}, status_code=400)


@router.post("/tasks")
async def tm_create_task(req: TmTaskCreate, request: Request):
    if _agent_completion(request, req.status):
        return JSONResponse({"error": "use complete_task for non-merge acceptance"}, status_code=403)
    raw_request_key = (
        request.headers.get("idempotency-key")
        or request.headers.get("x-request-id")
        or ""
    )
    try:
        request_key = _tm.normalize_task_create_request_key(raw_request_key)
    except _tm.TaskCreateRequestError as exc:
        return JSONResponse(
            {
                "error": str(exc),
                "reason": exc.reason,
                "request_key": exc.request_key,
            },
            status_code=400,
        )
    command = (req.acceptance_command or "").strip()
    caller_scope = ""
    actor = None
    goal = req.goal_fields()
    oracle_requested = bool(req.acceptance_required or req.acceptance_manifest or goal)
    if command or oracle_requested:
        from app.mcp_proof import caller_may_use_orchestrator_privilege

        if not caller_may_use_orchestrator_privilege(request):
            return JSONResponse(
                {"error": "acceptance_command is orchestrator-only"},
                status_code=403,
            )
        if oracle_requested:
            try:
                actor, caller_scope = _acceptance_actor(request)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
        else:
            session_id = request.headers.get("x-orchestra-session-id", "").strip()
            if session_id:
                from app.db import get_session

                caller = get_session(session_id)
                caller_scope = str((caller or {}).get("scope") or "").strip()
                if not caller_scope:
                    return JSONResponse(
                        {"error": "acceptance_command caller has no project scope"},
                        status_code=403,
                    )
    try:
        def _do():
            project = req.project
            scope = req.scope
            if (command or goal) and caller_scope:
                resolved_project = _resolve_task_project_id("", caller_scope)
                if project and _resolve_task_project_id(project, "") != resolved_project:
                    raise ValueError(
                        "acceptance_command create is limited to caller's project"
                    )
                if scope and _resolve_task_project_id("", scope) != resolved_project:
                    raise ValueError(
                        "acceptance_command create is limited to caller's project"
                    )
                project = resolved_project
                scope = ""
            return _tm.api_create_task(
                project, req.title, req.price, req.description, req.assignee, req.status,
                scope=scope, priority=req.priority,
                acceptance_command=command,
                acceptance_manifest=req.acceptance_manifest,
                acceptance_required=req.acceptance_required,
                acceptance_actor=actor,
                request_key=request_key,
                **goal,
            )
        return await asyncio.to_thread(_do)
    except _tm.TaskCreateRequestError as e:
        headers = {"Retry-After": "1"} if e.reason == "IDEMPOTENCY_REQUEST_PENDING" else None
        return JSONResponse(
            {
                "error": str(e),
                "reason": e.reason,
                "request_key": e.request_key,
            },
            status_code=409,
            headers=headers,
        )
    except (ValueError, RuntimeError) as e:
        payload = {"error": str(e)}
        reason = getattr(e, "reason", "")
        if reason:
            payload["reason"] = reason
        return JSONResponse(payload, status_code=400)


@router.get("/task-create-requests/{request_key}")
async def tm_task_create_status(
    request_key: str,
    project: str = "",
    scope: str = "",
):
    try:
        return await asyncio.to_thread(
            _tm.api_task_create_status,
            request_key,
            project_id=project,
            scope=scope,
        )
    except _tm.TaskCreateRequestError as exc:
        return JSONResponse(
            {
                "error": str(exc),
                "reason": exc.reason,
                "request_key": exc.request_key,
            },
            status_code=400,
        )
    except (ValueError, RuntimeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)


@router.get("/tasks")
async def tm_list_tasks(project: str = "", status: str = "", assignee: str = "",
                        scope: str = "", tags: str = ""):
    wanted = [tag for tag in (t.strip() for t in tags.split(",")) if tag]
    try:
        def _do():
            proj = project
            # V-621: с известным scope тег проверяется по собственному каталогу
            # вызывающего — чужой тег не проходит валидацию и не попадает в выдачу.
            known = own_catalog(scope) if scope else catalog()
            if wanted:
                return _tm.api_list_tasks("", status, assignee, tags=wanted, catalog_scope=scope)
            if project and known.by_tag(project) is not None:
                return _tm.api_list_tasks("", status, assignee, tags=[project], catalog_scope=scope)
            if project:
                proj = _resolve_task_project_id(project, "")
            elif scope:
                proj = _resolve_scope_project_id(scope)
                if not proj:
                    return {"tasks": [], "count": 0, "total_debt": "0"}
            return _tm.api_list_tasks(proj, status, assignee)
        return await asyncio.to_thread(_do)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.get("/tasks/{par}")
async def tm_get_task(par: str, project: str = "", scope: str = ""):
    try:
        def _do():
            resolved_project = _resolve_task_project_id(project, scope)
            return _tm.api_get_task(par, project=resolved_project)
        return await asyncio.to_thread(_do)
    except ValueError as e:
        code = 404 if "not found" in str(e).lower() else 400
        return JSONResponse({"error": str(e)}, status_code=code)


@router.put("/tasks/{par}")
async def tm_update_task(
    par: str,
    req: TmTaskUpdate,
    request: Request,
    project: str = "",
    scope: str = "",
):
    if _agent_completion(request, req.status):
        return JSONResponse({"error": "use complete_task for non-merge acceptance"}, status_code=403)
    try:
        caller_scope = ""
        requested_command = (req.acceptance_command or "").strip()
        goal = req.goal_fields()
        if req.accept_action or req.expected_revision or req.rebase_base:
            goal.update(accept_action=req.accept_action, expected_revision=req.expected_revision,
                        rebase_base=req.rebase_base)
        if (req.clear_acceptance_command or req.clear_acceptance_oracle) and (requested_command or goal):
            raise ValueError(
                "acceptance_command and clear_acceptance_command are mutually exclusive"
            )
        command_update = (
            "" if (req.clear_acceptance_command or req.clear_acceptance_oracle)
            else (requested_command or None)
        )
        manifest_update = [] if req.clear_acceptance_oracle else req.acceptance_manifest
        required_update = False if req.clear_acceptance_oracle else req.acceptance_required
        oracle_update = manifest_update is not None or required_update is not None or bool(goal)
        actor = None
        if command_update is not None or oracle_update:
            from app.mcp_proof import PROOF_HEADER, caller_may_use_orchestrator_privilege, check_mcp_proof

            session_id = request.headers.get("x-orchestra-session-id", "").strip()
            if (not caller_may_use_orchestrator_privilege(request)
                    or (req.accept_action and not check_mcp_proof(session_id, request.headers.get(PROOF_HEADER, "")))):
                return JSONResponse(
                    {"error": "acceptance_command is orchestrator-only"},
                    status_code=403,
                )
            if oracle_update:
                try:
                    actor, caller_scope = _acceptance_actor(request)
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=403)
            elif session_id:
                try:
                    actor, caller_scope = _acceptance_actor(request)
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=403)

        def _do():
            if (command_update is not None or oracle_update) and caller_scope:
                resolved_project = _resolve_task_project_id("", caller_scope)
                if project and _resolve_task_project_id(project, "") != resolved_project:
                    raise ValueError(
                        "acceptance_command update is limited to caller's project"
                    )
                if scope and _resolve_task_project_id("", scope) != resolved_project:
                    raise ValueError(
                        "acceptance_command update is limited to caller's project"
                    )
            else:
                resolved_project = _resolve_task_project_id(project, scope)
            return _tm.api_update_task(
                par, req.title, req.description, req.price, req.status, req.assignee,
                project=resolved_project, priority=req.priority,
                acceptance_command=command_update,
                acceptance_manifest=manifest_update,
                acceptance_required=required_update,
                acceptance_actor=actor,
                tags=req.tags,
                catalog_scope=scope,
                **goal,
            )
        return await asyncio.to_thread(_do)
    except (ValueError, RuntimeError) as e:
        code = 404 if "not found" in str(e).lower() else 400
        payload = {"error": str(e)}
        reason = getattr(e, "reason", "")
        if reason:
            payload["reason"] = reason
        return JSONResponse(payload, status_code=code)
