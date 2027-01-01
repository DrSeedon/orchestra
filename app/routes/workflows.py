"""Launch native workflows and confine their callbacks to the run roster."""

import ast
import asyncio
import hmac
import json
import re
import shlex
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import (
    db,
    initial_deliveries,
    message_deliveries,
    worker_templates,
    workflow_candidates,
    workflow_runs as runs,
)
from app.auth import check_internal_token
from app.bg_jobs import bg_manager
from app.mcp_proof import (
    ACP_MCP_TOKEN_HEADER, PROOF_HEADER, WORKFLOW_ID_HEADER, WORKFLOW_TOKEN_HEADER,
    check_mcp_proof, issue_workflow_token,
)
from app.models import (
    ALIASES, HUB_OPUS_MODELS, MODELS, ensure_project_model_allowed, ensure_spawn_allowed,
    get_model_spec, resolve_model,
)
from app.pipeline import get_role, validate_spawn
from app.routes import bg
from app.routes.system import _safe_file_target
from app.runner.spool import atomic_write_json
from app.tool_scoping import WORKFLOW_ROLES, parse_disabled_tools, validate_workflow_source

router = APIRouter(prefix="/api/workflows", tags=["workflows"])


class WorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    description: str = Field(min_length=1, max_length=500, pattern=r"^[^\r\n]+$")
    workflow: str = ""
    script: str = ""
    script_path: str = ""
    args: dict = Field(default_factory=dict)
    cwd: str = ""
    timeout_s: int = Field(default=3600, ge=30, le=14400, strict=True)
    max_workers: int = Field(default=8, ge=1, le=24, strict=True)

    @model_validator(mode="after")
    def validate_source(self):
        if not self.description.strip():
            raise ValueError("a goal is required")
        validate_workflow_source(self.workflow, self.script, self.script_path)
        return self


class CouncilArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["A", "B", "C"]
    brief: str
    models: list[str] = Field(min_length=2, max_length=4)
    repo_path: str = "."
    hybrid: str = ""
    synthesizer_seat: int = Field(default=-1, ge=-1)

    @model_validator(mode="after")
    def validate_council(self):
        if not self.brief.strip() or len(self.brief.encode()) > 16 * 1024:
            raise ValueError("brief must be nonempty and at most 16 KiB")
        if "hybrid" in self.model_fields_set and (self.mode != "C" or not self.hybrid.strip()):
            raise ValueError("hybrid must be nonempty and requires mode C")
        if self.synthesizer_seat >= len(self.models):
            raise ValueError("synthesizer_seat outside council")
        if not self.repo_path.strip():
            raise ValueError("empty repo_path")
        try:
            self.models = [resolve_model(model) for model in self.models]
        except ValueError:
            raise ValueError("unknown or retired council model") from None
        if not all(model in MODELS for model in self.models) or len(set(self.models)) != len(self.models):
            raise ValueError("council models must be registered and distinct")
        # Use the underlying model family across accounts, Hub and native routes.
        families = set()
        for model in self.models:
            name = get_model_spec(model).underlying_model or model
            families.add(name.rsplit("/", 1)[-1].removeprefix("hub-").split("-", 1)[0].lower())
        if len(families) != len(self.models):
            raise ValueError("council requires distinct model families")
        return self


def council_args(req, parent, cwd):
    args = CouncilArgs.model_validate(req.args)
    if req.max_workers < len(args.models):
        raise ValueError("max_workers must cover all council seats")
    repo = project_path(parent, cwd / args.repo_path)
    if not repo.is_dir():
        raise ValueError("repo_path must be a directory")
    pipeline = parent.get("pipeline") or "default"
    validate_spawn(pipeline, parent.get("role") or "orchestrator", "worker")
    for model in args.models:
        ensure_project_model_allowed(model, parent["scope"], repo_path=str(repo))
        ensure_spawn_allowed(model, role="worker", pipeline=pipeline, scope=parent["scope"])
    return args.model_dump(exclude_unset=True) | {"repo_path": str(repo)}


def parent_role(parent):
    if not parent or parent["status"] in {"archived", "closed"}:
        raise PermissionError("inactive parent")
    role = parent.get("role") or ("orchestrator" if parent.get("is_orchestrator") else "worker")
    model = parent["model"].lower()
    if (role not in WORKFLOW_ROLES or ALIASES.get(model, model) in HUB_OPUS_MODELS
            or "workflow_run" in parse_disabled_tools(parent.get("disabled_tools"))
            or db.kv_get(f"workflow_child:{parent['id']}")):
        raise PermissionError("workflows forbidden for this parent")
    spec = get_role(parent.get("pipeline") or "default", role)
    if not spec or not spec.can_spawn or "workflow_run" in spec.disabled_tools:
        raise PermissionError("workflow not admitted by pipeline")
    return spec


def caller(request):
    session_id = request.headers.get("x-orchestra-session-id", "")
    if (not check_internal_token(request.headers.get("authorization", ""))
            or not check_mcp_proof(session_id, request.headers.get(PROOF_HEADER, ""))):
        raise HTTPException(403, "parent MCP authentication required")
    parent = db.get_session(session_id)
    try:
        parent_role(parent)
    except (ValueError, PermissionError) as error:
        raise HTTPException(403, str(error)) from error
    return parent


def project_path(parent, candidate):
    path = _safe_file_target(str(candidate))
    roots = [parent["scope"], parent.get("worktree_path")]
    if not path or not any(root and path.is_relative_to(Path(root).resolve()) for root in roots):
        raise PermissionError("path outside workflow project")
    return path


@router.post("/run", status_code=202)
async def launch(req: WorkflowRequest, request: Request):
    parent = caller(request)
    try:
        cwd = project_path(parent, Path(parent["scope"]) / req.cwd)
        if not cwd.is_dir():
            raise ValueError("workflow cwd must exist")
        script, args, provenance = req.script, req.args, {}
        if req.workflow:
            args = council_args(req, parent, cwd)
            script, provenance = await asyncio.to_thread(runs.council_source)
        elif req.script_path:
            source = project_path(parent, cwd / req.script_path)
            if not source.is_file():
                raise ValueError("not a workflow file")
            script = source.read_text(encoding="utf-8")
        compile(script, "script.py", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    except SyntaxError as error:
        reason = "return outside function" if error.msg == "'return' outside function" else "invalid syntax"
        raise HTTPException(400, f"Workflow line {error.lineno or 1}: {reason}") from None
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except (OSError, ValueError) as error:
        raise HTTPException(400, str(error)) from error

    run_id = f"wf-{uuid.uuid4().hex[:10]}"
    folder = runs.directory(run_id)
    folder.mkdir(mode=0o700, parents=True)
    state = dict(run_id=run_id, description=req.description, parent_session_id=parent["id"],
                 parent_name=parent["name"], scope=parent["scope"], max_workers=req.max_workers,
                 created_at=datetime.now(timezone.utc).isoformat(), **provenance)
    (folder / "script.py").write_text(script, encoding="utf-8")
    atomic_write_json(
        folder / "request.json",
        dict(state, args=args, cwd=str(cwd), timeout_s=req.timeout_s, script_path=req.script_path),
    )
    runs.save(run_id, "workers.json", {"workers": {}})
    config = {"workflow_run_id": run_id, "agent_workload": True, "cwd": str(runs.ROOT),
              "command": shlex.join([runs.PYTHON, "-m", "app.workflow_runner", str(folder)])}
    job = await bg_manager.create(
        job_type="run", config=config, message=f"Workflow {run_id}: {req.description}",
        target_session_id=parent["id"], target_name=parent["name"], target_scope=parent["scope"],
        created_by=parent["name"], creator_session_id=parent["id"], timeout_seconds=req.timeout_s,
    )
    state.update(status="failed" if job.get("error") else "active", bg_job_id=job.get("id"))
    runs.save(run_id, "state.json", state)
    if job.get("error"):
        raise HTTPException(409, job["error"])
    return {"run_id": run_id, "bg_job_id": job["id"], "results_path": str(folder / "results.json"),
            "notice": f"Parent wakes automatically. Cancel with bg_cancel(job_id='{job['id']}')."}


@router.get("/{run_id}")
async def status(run_id: str, request: Request):
    parent = caller(request)
    try:
        state = runs.read(run_id)
    except (ValueError, OSError) as error:
        raise HTTPException(404, "unknown workflow") from error
    if state["parent_session_id"] != parent["id"] or state["scope"] != parent["scope"]:
        raise HTTPException(403, "different parent")
    folder = runs.directory(run_id)
    events = bg._workflow_journal(folder / "journal.jsonl")
    with db._conn() as connection:
        candidates = [dict(row) for row in connection.execute(
            "SELECT * FROM candidate_result_receipts WHERE workflow_run_id=? AND parent_session_id=?",
            (run_id, parent["id"]),
        )]
    return dict(state, results_path=str(folder / "results.json"), workers=list(runs.workers(run_id).values()),
                candidate_result_receipts=candidates,
                phases=[event.get("phase") for event in events if event.get("type") == "phase"],
                journal=events[-20:])


def receipt(run, delivery_id, target_id=None):
    delivery_id = message_deliveries._validate_id(delivery_id)
    row = message_deliveries._row(delivery_id)
    if row:
        session_id = row["target_session_id"]
    else:
        with db._conn() as connection:
            initial = connection.execute(
                "SELECT * FROM initial_deliveries WHERE delivery_id=? AND scope=?",
                (delivery_id, run["scope"]),
            ).fetchone()
        if not initial:
            raise PermissionError("unknown delivery")
        session_id = initial["session_id"]
    worker = next((w for w in runs.workers(run["run_id"]).values()
                   if w["session_id"] == session_id and w["scope"] == run["scope"]), None)
    if (target_id and target_id != session_id) or not worker:
        raise PermissionError("unrelated delivery")
    resource = (message_deliveries._resource(row, acceptance="ALREADY_ACCEPTED") if row
                else initial_deliveries._resource(initial))
    anchor = (row or initial)["user_log_id"]
    # SSE history carries the current session status even on earlier turn ends.
    # Let the SDK distinguish intermediate ends on replay and reconnect.
    if anchor:
        with db._conn() as connection:
            wait_id = connection.execute("""
                SELECT MAX(id) FROM logs WHERE session_id=? AND id>?
                   AND type='status' AND content='waiting for bg jobs'
            """, (session_id, anchor)).fetchone()[0]
        if wait_id:
            resource["background_wait_log_id"] = wait_id
    return dict(resource, user_log_id=anchor,
                candidate_result_required=bool(worker.get("assignment")),
                restart_pending=runs.restart_pending(session_id))


class CandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str
    name: str
    delivery_id: str
    result_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.post("/{run_id}/candidate-result")
async def candidate_result(run_id: str, req: CandidateRequest, request: Request):
    run = getattr(request.state, "workflow_run", None)
    if not run or run["run_id"] != run_id or req.scope != run["scope"]:
        raise HTTPException(403, "workflow grant required")
    try:
        runs.active(run_id)
        worker = runs.member(run, req.name)
        if runs.restart_pending(worker["session_id"]):
            raise ValueError("worker recovering")
        proof = workflow_candidates.preserve(run, worker, req.delivery_id, req.result_sha256)
    except (PermissionError, KeyError) as error:
        raise HTTPException(403, "workflow grant denied") from error
    except ValueError as error:
        raise HTTPException(409, "workflow result could not be confirmed") from error
    return {"candidate_result_receipt": proof}


async def authorize(request):
    headers = request.headers
    if any(key in headers for key in ("authorization", "cookie", "x-orchestra-session-id",
                                      PROOF_HEADER, ACP_MCP_TOKEN_HEADER)):
        raise PermissionError("mixed workflow credentials")
    run_id = headers[WORKFLOW_ID_HEADER]
    run = runs.active(run_id)
    expected = issue_workflow_token(run_id, run["parent_session_id"])
    if not expected or not hmac.compare_digest(expected, headers[WORKFLOW_TOKEN_HEADER]):
        raise PermissionError("invalid workflow token")
    parent = db.get_session(run["parent_session_id"])
    if (not parent or parent["status"] in {"archived", "closed"}
            or parent["scope"] != run["scope"] or parent["name"] != run["parent_name"]):
        raise PermissionError("parent changed")
    request.state.workflow_run = run
    path, method = request.scope["path"], request.method
    query = request.query_params
    if any(value != run["scope"] for value in query.getlist("scope")):
        raise PermissionError("wrong scope")
    if method == "GET" and (match := re.fullmatch(r"/api/message-deliveries/([\da-f-]+)", path)):
        request.state.workflow_receipt = receipt(run, match[1])
        return
    if method == "GET" and re.fullmatch(r"/api/worker-templates/([^/]+)", path):
        parent_role(parent)
        return
    if method == "POST":
        body = await request.json()
        runs.active(run_id)
        if not isinstance(body, dict) or body.get("scope") != run["scope"]:
            raise PermissionError("wrong scope")
        if path == f"/api/workflows/{run_id}/candidate-result":
            runs.member(run, body["name"])
            return
        if path == "/api/sessions":
            if body.get("parent_name") != run["parent_name"] or body.get("is_orchestrator"):
                raise PermissionError("wrong parent or session kind")
            return
    match = re.fullmatch(r"/api/sessions/([\w.-]+)(?:/([a-z-]+))?", path)
    if not match or (method != "POST" and query.get("scope") != run["scope"]):
        raise PermissionError("not a worker endpoint")
    name, action = match.groups()
    worker = runs.member(run, name)
    request.state.workflow_worker = worker
    if method == "GET" and action in {None, "stream", "logs", "wip"}:
        if action == "stream" and query.get("delivery_id"):
            receipt(run, query["delivery_id"], worker["session_id"])
        return
    if method == "DELETE" and not action and not worker["keep_branch"] and "force" not in query:
        if not runs.restart_pending(worker["session_id"]):
            runs.recover_candidate(run, worker)
        return
    if method == "POST":
        if action == "stop":
            return
        if action in {"send", "initial-deliveries"} and body.get("sender") == run["parent_name"]:
            delivery_id = message_deliveries._validate_id(body["delivery_id"])
            existing = message_deliveries._row(delivery_id)
            if existing and (existing["target_session_id"] != worker["session_id"]
                             or existing["source_principal"] != f"workflow:{run_id}"):
                raise PermissionError("unrelated delivery")
            if action == "send" or delivery_id == worker["initial_delivery_id"]:
                return
    raise PermissionError("forbidden workflow operation")


def _workflow_template_accept_criterion_response(template_id: str) -> JSONResponse:
    code = "workflow_template_accept_criterion_forbidden"
    msg = (
        f"workflow children cannot use template '{template_id}' because it declares "
        "accept_criterion (workflow children do not support task goal/acceptance fields)"
    )
    return JSONResponse({"error": {"code": code, "message": msg}, "code": code}, status_code=403)


async def spawn(req, request, create):
    run = request.state.workflow_run
    async with runs.lock(run["run_id"]):
        try:
            runs.active(run["run_id"])
            parent = db.get_session(run["parent_session_id"])
            role = parent_role(parent)
            parent_pipeline = parent.get("pipeline") or "default"
            child = get_role(parent_pipeline, req.role)
            if (not child or child.is_orchestrator or req.is_orchestrator or req.standalone
                    or (req.role not in role.can_spawn and "*" not in role.can_spawn)
                    or req.pipeline or req.profile or req.mcp_servers or req.tg_topic or req.kesha_worker
                    or req.auto_task_acceptance_command or req.model_policy_override_reason
                    or req.scope != run["scope"] or req.parent_name != run["parent_name"]
                    or not req.initial_delivery_id or not req.initial_task_title or not req.use_worktree
                    or "model" not in req.model_fields_set):
                raise PermissionError("workflow child not permitted")

            template_ref = (req.template or "").strip()
            if template_ref:
                try:
                    tpl, _ = await asyncio.to_thread(
                        worker_templates.resolve_template_for_request,
                        request,
                        template_ref,
                        raw_scope=run["scope"],
                        target_role=req.role,
                        target_is_orchestrator=False,
                        pipeline=parent_pipeline,
                    )
                except worker_templates.WorkerTemplateError as exc:
                    return JSONResponse(
                        {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                        status_code=exc.status_code,
                    )
                if tpl.accept_criterion.strip():
                    return _workflow_template_accept_criterion_response(tpl.id)
            else:
                rendered_hdr = worker_templates.parse_rendered_template_header(req.initial_task_title)
                if rendered_hdr is not None:
                    hdr_tid, hdr_sha8, _hdr_tier = rendered_hdr
                    tpl = None
                    try:
                        tpl, _ = await asyncio.to_thread(
                            worker_templates.resolve_template_for_request,
                            request,
                            f"{hdr_tid}@{hdr_sha8}",
                            raw_scope=run["scope"],
                            target_role=req.role,
                            target_is_orchestrator=False,
                            pipeline=parent_pipeline,
                        )
                    except worker_templates.TemplateChangedError:
                        try:
                            tpl, _ = await asyncio.to_thread(
                                worker_templates.resolve_template_for_request,
                                request,
                                hdr_tid,
                                raw_scope=run["scope"],
                                target_role=req.role,
                                target_is_orchestrator=False,
                                pipeline=parent_pipeline,
                            )
                        except worker_templates.TemplateAccessDeniedError as exc:
                            return JSONResponse(
                                {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                                status_code=exc.status_code,
                            )
                        except worker_templates.WorkerTemplateError:
                            tpl = None
                    except worker_templates.TemplateAccessDeniedError as exc:
                        return JSONResponse(
                            {"error": {"code": exc.code, "message": str(exc)}, "code": exc.code},
                            status_code=exc.status_code,
                        )
                    except worker_templates.WorkerTemplateError:
                        tpl = None
                    if tpl is not None and tpl.accept_criterion.strip():
                        return _workflow_template_accept_criterion_response(tpl.id)

            if req.goal_fields():
                raise PermissionError("workflow child not permitted")
            project_path(parent, req.cwd)
            repo = project_path(parent, req.repo_path)
            resolved = ALIASES.get(req.model.strip().lower(), req.model.strip())
            ensure_project_model_allowed(resolved, run["scope"], repo_path=str(repo))
            req.planned_initial_turn = True
            req.disabled_tools = sorted(set(req.disabled_tools) | {"workflow_run"})
            roster = runs.workers(run["run_id"])
            if req.name in roster:
                worker = runs.member(run, req.name)
                if worker["intent"] == runs.intent(req):
                    return {**worker, "id": worker["session_id"]}
                raise PermissionError("different spawn intent")
            if any(worker["initial_delivery_id"] == req.initial_delivery_id for worker in roster.values()):
                raise PermissionError("delivery already bound to another workflow worker")
            if len(roster) >= run["max_workers"]:
                raise PermissionError("workflow max_workers reached")
        except (ValueError, KeyError, PermissionError) as error:
            raise HTTPException(403, str(error)) from error
        return await create(req, request)
