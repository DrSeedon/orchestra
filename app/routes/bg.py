"""Background Jobs API routes."""

import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.deps import manager

router = APIRouter(prefix="/api/bg", tags=["bg-jobs"])
_WORKFLOW_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_WORKFLOW_HEADERS = {"Cache-Control": "no-store, private, max-age=0"}
WORKFLOW_RUNS_DIR = Path(__file__).resolve().parents[2] / "data" / "workflow-runs"


class EvalGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str
    manifest: dict
    expected_hash: str
    approval_ref: str
    expires_at: float
    token_policy: str
    fixture_inputs: dict[str, str] | None = None
    run_order_csv: str = ""


class EvalBindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant_id: str
    task_id: str
    manifest_hash: str
    run_id: str


class EvalDispatchRequest(EvalBindRequest):
    invocation: int = Field(strict=True, ge=0, lt=56)
    slot_id: str
    prompt: str
    model: str
    effort: str


def _eval_error(error):
    from app.temp_rules import RuleError
    status = error.status_code if isinstance(error, RuleError) else (
        403 if isinstance(error, PermissionError) else 400)
    return JSONResponse({"error": str(error)}, status_code=status)


@router.post("/eval/grants")
def issue_eval_grant(req: EvalGrantRequest, request: Request):
    from app import eval_admission
    from app.routes.temp_rules import _actor
    from app.temp_rules import RuleError
    try:
        return eval_admission.issue(_actor(request), **req.model_dump())
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "owner permission record already used for a grant"}, status_code=409)
    except (ValueError, PermissionError, RuleError) as error:
        return _eval_error(error)


@router.post("/eval/bind")
def bind_eval_grant(req: EvalBindRequest, request: Request):
    from app import eval_admission
    from app.routes.temp_rules import _actor
    from app.temp_rules import RuleError
    try:
        return eval_admission.bind(_actor(request), **req.model_dump())
    except (ValueError, PermissionError, RuleError) as error:
        return _eval_error(error)


@router.post("/eval/dispatch")
async def dispatch_eval(req: EvalDispatchRequest, request: Request):
    from app import eval_admission
    from app.auth import check_internal_token
    # Background runners use the existing internal transport. This is not issuance
    # authority: only an already bound, immutable server grant can authorize a call.
    if not check_internal_token(request.headers.get("authorization", "")):
        return JSONResponse({"error": "internal workflow transport required"}, status_code=403)
    dispatch = asyncio.create_task(eval_admission.dispatch(**req.model_dump(),
        scheduler_available=bool(getattr(request.app.state, "agent_cgroup", ""))))
    async def disconnected():
        # Body parsing is complete. Wait for the ASGI disconnect event directly;
        # is_disconnected() uses an inner cancel scope which can absorb teardown
        # cancellation and leave a detached watcher running after dispatch finishes.
        while True:
            if (await request.receive()).get("type") == "http.disconnect":
                return
    caller = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait({dispatch, caller}, return_when=asyncio.FIRST_COMPLETED)
        if caller in done:
            await caller
            # Request cancellation is not evidence that remote inference stopped.
            # Keep an already consumed reservation unresolved and stop locally.
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)
            return JSONResponse({"error": "evaluation caller disconnected; outcome unknown"}, status_code=409)
        return await dispatch
    except (ValueError, PermissionError) as error:
        return _eval_error(error)
    finally:
        caller.cancel()
        dispatch.cancel()
        await asyncio.gather(caller, dispatch, return_exceptions=True)


@router.get("/eval/grants/{grant_id}")
def eval_grant_receipt(grant_id: str, request: Request):
    from app import eval_admission
    from app.auth import check_internal_token
    if not check_internal_token(request.headers.get("authorization", "")):
        return JSONResponse({"error": "internal workflow transport required"}, status_code=403)
    try:
        return eval_admission.snapshot(grant_id)
    except ValueError as error:
        return _eval_error(error)


def _workflow_run_dir(run_id: str) -> Path | None:
    if not _WORKFLOW_RUN_ID.fullmatch(run_id):
        return None
    root = WORKFLOW_RUNS_DIR.resolve()
    run_dir = (root / run_id).resolve()
    try:
        run_dir.relative_to(root)
    except ValueError:
        return None
    return run_dir


def _read_workflow_json(path: Path, *, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _workflow_journal(path: Path) -> list[dict]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    rows = []
    lines = raw.splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            if index == len(lines) - 1 and not line.endswith(b"\n"):
                break
            raise
        if isinstance(event, dict):
            rows.append(event)
    return rows


def _workflow_tasks(request: dict) -> list[list[dict]]:
    if request.get("mode") == "stages":
        return [stage.get("tasks", []) for stage in request.get("stages", [])]
    return [request.get("tasks", [])]


def _workflow_answer_preview(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(str(text).split())
    return text[:280] + ("…" if len(text) > 280 else "")


def _workflow_finished(run_dir: Path) -> bool:
    manifest = run_dir / "manifest.json"
    journal = run_dir / "journal.jsonl"
    try:
        data = _read_workflow_json(manifest, default={})
        if isinstance(data, dict) and isinstance(data.get("finished"), bool):
            return data["finished"]
        return manifest.is_file() and (
            not journal.exists() or manifest.stat().st_mtime_ns >= journal.stat().st_mtime_ns
        )
    except OSError:
        return manifest.is_file()


def _workflow_detail(run_id: str, run_dir: Path) -> dict:
    request = _read_workflow_json(run_dir / "request.json", default={}) or {}
    manifest = _read_workflow_json(run_dir / "manifest.json", default={}) or {}
    events = _workflow_journal(run_dir / "journal.jsonl")
    finished = _workflow_finished(run_dir)
    latest_by_key = {}
    for event in events:
        key = event.get("call_key")
        if key:
            previous = latest_by_key.get(str(key), {})
            latest_by_key[str(key)] = {**previous, **event, "label": event.get("label") or previous.get("label", "")}

    result = manifest.get("result")
    flat_results = []
    def flatten(value):
        if isinstance(value, list):
            for item in value:
                flatten(item)
        else:
            flat_results.append(value)
    flatten(result or [])

    stages = []
    tasks_flat = [task for group in _workflow_tasks(request) for task in group]
    task_states = {}
    for label, event in latest_by_key.items():
        if event.get("label"):
            task_states[str(event["label"])] = event
    for step in manifest.get("steps", []):
        if isinstance(step, dict) and step.get("label"):
            task_states[str(step["label"])] = step
    all_steps = [step for step in manifest.get("steps", []) if isinstance(step, dict)]
    if len(all_steps) == len(tasks_flat):
        for index, step in enumerate(all_steps):
            label = str(tasks_flat[index].get("label") or f"Task {index + 1}")
            task_states.setdefault(label, step)

    global_index = 0
    for stage_no, group in enumerate(_workflow_tasks(request)):
        items = []
        for task_no, task in enumerate(group):
            label = str(task.get("label") or f"Task {task_no + 1}")
            event = task_states.get(label, {})
            status = "pending"
            reason = event.get("reason") or event.get("event")
            if reason == "completed":
                status = "completed" if event.get("value") is not None else "failed"
            elif reason == "slot_waiting":
                status = "waiting"
            elif reason in {"prepare_failed", "schema_invalid", "skipped", "accounting_failed"}:
                status = "failed"
            elif reason in {"task_started", "dispatched", "attempt_finished", "slot_acquired"}:
                status = "running"
            value = flat_results[global_index] if global_index < len(flat_results) else None
            if value is not None:
                status = "completed"
            elif manifest and (manifest.get("complete") or manifest.get("partial_reason")) and status == "pending":
                status = "failed"
            call_key = str(value.get("value_id")) if isinstance(value, dict) else str(event.get("call_key") or "")
            result_url = f"/api/bg/workflows/{run_id}/results/{global_index}"
            items.append({
                "index": task_no,
                "global_index": global_index,
                "label": label,
                "model": str(task.get("model") or "gpt-6-luna"),
                "status": status,
                "reason": str(event.get("reason") or (event.get("event") if status == "failed" else "") or ""),
                "position": event.get("position"),
                "error": str(event.get("error") or ""),
                "answer_preview": _workflow_answer_preview(value.get("data")) if finished and isinstance(value, dict) else None,
                "result_url": result_url if finished and value is not None else "",
                "call_key": call_key,
            })
            global_index += 1
        stages.append({"index": stage_no, "tasks": items})

    tasks = [task for stage in stages for task in stage["tasks"]]
    counts = {state: sum(task["status"] == state for task in tasks)
              for state in ("running", "waiting", "completed", "failed", "pending")}
    created_at = request.get("dashboard", {}).get("created_at")
    if not created_at:
        try:
            created_at = datetime.fromtimestamp((run_dir / "request.json").stat().st_mtime, timezone.utc).isoformat()
        except FileNotFoundError:
            created_at = ""
    ended_at = ""
    if manifest:
        try:
            ended_at = datetime.fromtimestamp((run_dir / "manifest.json").stat().st_mtime, timezone.utc).isoformat()
        except FileNotFoundError:
            pass
    try:
        started = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        ended = datetime.fromisoformat(ended_at.replace("Z", "+00:00")) if ended_at else datetime.now(timezone.utc)
        elapsed_seconds = max(0, int((ended - started).total_seconds()))
    except (AttributeError, TypeError, ValueError):
        elapsed_seconds = None
    return {
        "run_id": run_id,
        "mode": request.get("mode", "parallel"),
        "task_id": request.get("dashboard", {}).get("task_id", ""),
        "repo": request.get("dashboard", {}).get("repo", ""),
        "budget_usd": request.get("dashboard", {}).get("budget_usd", manifest.get("budget_usd")),
        "max_calls": request.get("dashboard", {}).get("max_calls"),
        "max_concurrency": request.get("dashboard", {}).get("max_concurrency"),
        "scheduler": manifest.get("scheduler") or {},
        "spent_usd": manifest.get("spent_usd", 0),
        "complete": bool(manifest.get("complete", False)),
        "finished": finished,
        "partial_reason": manifest.get("partial_reason"),
        "elapsed_seconds": elapsed_seconds,
        "counts": counts,
        "stages": stages,
        "available": bool(tasks_flat),
    }


class WorkflowSlotRequest(BaseModel):
    request_id: str
    run_id: str
    label: str = ""


class WorkflowSlotRelease(BaseModel):
    request_id: str


@router.post("/workflow-scheduler/acquire")
async def bg_workflow_slot_acquire(req: WorkflowSlotRequest, request: Request):
    if not req.request_id or len(req.request_id) > 512 or not req.run_id or len(req.run_id) > 128:
        return JSONResponse({"error": "invalid workflow slot identity"}, status_code=400)
    if not getattr(request.app.state, "agent_cgroup", ""):
        required = bool(getattr(request.app.state, "agent_cgroup_required", False))
        return JSONResponse({
            "error": "agent cgroup unavailable",
            "detail": getattr(request.app.state, "agent_cgroup_error", ""),
            "scheduler_missing": not required,
        }, status_code=503 if required else 404)
    try:
        from app.workflow_scheduler import get_scheduler
        return get_scheduler().acquire(req.request_id, req.run_id, req.label)
    except (OSError, RuntimeError, ValueError) as error:
        return JSONResponse({"error": f"workflow scheduler unavailable: {error}"}, status_code=503)


@router.post("/workflow-scheduler/release")
async def bg_workflow_slot_release(req: WorkflowSlotRelease):
    from app.workflow_scheduler import get_scheduler
    scheduler = get_scheduler()
    scheduler.release(req.request_id)
    return {"released": True, **scheduler.snapshot()}


@router.get("/workflow-scheduler")
async def bg_workflow_scheduler_status(request: Request):
    if not getattr(request.app.state, "agent_cgroup", ""):
        required = bool(getattr(request.app.state, "agent_cgroup_required", False))
        return JSONResponse({
            "error": "agent cgroup unavailable",
            "scheduler_missing": not required,
        }, status_code=503 if required else 404)
    from app.workflow_scheduler import get_scheduler
    return get_scheduler().snapshot()


@router.get("/workflows/{run_id}")
async def bg_workflow_detail(run_id: str, request: Request):
    run_dir = _workflow_run_dir(run_id)
    if run_dir is None:
        return JSONResponse({"error": "not found"}, status_code=404, headers=_WORKFLOW_HEADERS)
    if not run_dir.is_dir():
        return JSONResponse({"error": "not found"}, status_code=404, headers=_WORKFLOW_HEADERS)
    try:
        detail = _workflow_detail(run_id, run_dir)
        if getattr(request.app.state, "agent_cgroup", ""):
            try:
                from app.workflow_scheduler import get_scheduler
                detail["scheduler"] = get_scheduler().snapshot()
            except (OSError, RuntimeError, ValueError):
                pass
        return JSONResponse(detail, headers=_WORKFLOW_HEADERS)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse(
            {"error": "workflow data unavailable"},
            status_code=500,
            headers=_WORKFLOW_HEADERS,
        )


@router.get("/workflows/{run_id}/results/{index}")
async def bg_workflow_result(run_id: str, index: int):
    run_dir = _workflow_run_dir(run_id)
    if run_dir is None or not run_dir.is_dir() or index < 0:
        return JSONResponse({"error": "not found"}, status_code=404, headers=_WORKFLOW_HEADERS)
    try:
        detail = _workflow_detail(run_id, run_dir)
        task = next((item for stage in detail["stages"] for item in stage["tasks"]
                     if item["global_index"] == index), None)
        call_key = (task or {}).get("call_key", "")
        if not re.fullmatch(r"[0-9a-f]{64}:[0-9]+", call_key):
            return JSONResponse({"error": "not found"}, status_code=404, headers=_WORKFLOW_HEADERS)
        path = (run_dir / "steps" / f"{call_key.replace(':', '-')}.json").resolve()
        path.relative_to(run_dir.resolve())
        value = _read_workflow_json(path)
        if value is None:
            return JSONResponse({"error": "not found"}, status_code=404, headers=_WORKFLOW_HEADERS)
        return JSONResponse(value, headers=_WORKFLOW_HEADERS)
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"error": "not found"}, status_code=404, headers=_WORKFLOW_HEADERS)


class BgJobCreateRequest(BaseModel):
    type: str
    config: dict = {}
    message: str = ""
    target_name: str = ""
    target_scope: str = ""
    timeout_seconds: int = 3600
    created_by: str = ""
    receipt_id: str = ""
    request_key: str = ""


def _load_bg_create_context(
    session_id: str,
    caller_session_id: str,
    *,
    resolve_local_run: bool,
    review_receipt_id: str = "",
) -> tuple[dict, dict | None, str | None, dict | None]:
    """Fetch target/caller session, optional review receipt, and resolve local run cwd off the event loop."""
    from app.db import get_session, review_receipt_get

    target = get_session(session_id) or {}
    caller_session = None
    resolved_cwd = None
    if resolve_local_run:
        if caller_session_id:
            caller_session = (
                target
                if caller_session_id == session_id and target
                else get_session(caller_session_id)
            )
        caller = caller_session or target
        candidates = (caller.get("worktree_path"), caller.get("cwd"), caller.get("scope"))
        cwd = next((Path(path) for path in candidates if path and Path(path).is_dir()), None)
        resolved_cwd = str(cwd) if cwd is not None else None
    receipt = review_receipt_get(review_receipt_id) if review_receipt_id else None
    return target, caller_session, resolved_cwd, receipt


@router.post("/jobs")
async def bg_job_create(req: BgJobCreateRequest, request: Request = None):
    from app.bg_jobs import _run_db_with_lock_retry, bg_manager

    scope = req.target_scope.rstrip("/")
    name = req.target_name
    if not scope or not name:
        return JSONResponse({"error": "target_name and target_scope required"}, status_code=400)
    session = manager.get_by_name(name, scope)
    if not session:
        return JSONResponse({"error": f"session '{name}' not found in scope"}, status_code=404)
    session_id = session.id
    if not str(session_id or "").strip():
        # Раньше пустой id уезжал в джоб и всплывал как 500 где-то ниже (#54).
        # Отказ на границе: 400 с причиной, которую видно вызывающему агенту.
        return JSONResponse(
            {"error": f"session '{name}' has no id — it cannot be a background job target; "
                      f"respawn the worker"},
            status_code=400,
        )
    header_idem = request.headers.get("idempotency-key", "").strip() if request else ""
    body_idem = str(req.request_key or "").strip()
    if header_idem and body_idem and header_idem != body_idem:
        return JSONResponse(
            {"error": "Idempotency-Key header and request_key mismatch"},
            status_code=400,
        )
    idempotency_key = header_idem or body_idem
    if len(idempotency_key) > 128:
        return JSONResponse(
            {"error": "idempotency_key exceeds 128 characters"},
            status_code=400,
        )
    config = dict(req.config)
    if "workflow_run_id" in config:
        return JSONResponse({"error": "reserved workflow job configuration"}, status_code=403)
    caller_session_id = request.headers.get("x-orchestra-session-id", "") if request else ""
    resolve_local_run = req.type == "run" and not config.get("host")
    review_job = req.type == "run" and bool(req.receipt_id)
    target, caller_session, resolved_cwd, receipt = await _run_db_with_lock_retry(
        _load_bg_create_context,
        session_id,
        caller_session_id,
        resolve_local_run=resolve_local_run,
        review_receipt_id=req.receipt_id if review_job else "",
        op_name="_load_bg_create_context",
    )
    from app.antigravity_acp import is_consumer_model
    creator_session_id = ""
    if is_consumer_model(target.get("model")):
        from app.mcp_proof import check_mcp_proof, PROOF_HEADER
        proof = request.headers.get(PROOF_HEADER, "") if request else ""
        if caller_session_id != session_id or not check_mcp_proof(caller_session_id, proof):
            return JSONResponse({"error": "antigravity_owned_job_proof_required"}, status_code=403)
        creator_session_id = caller_session_id
    if resolve_local_run:
        if caller_session and not caller_session.get("is_orchestrator"):
            config["agent_workload"] = True
        if resolved_cwd is None:
            return JSONResponse(
                {"error": "no existing caller worktree, cwd, or scope directory for local run"},
                status_code=400,
            )
        config["cwd"] = resolved_cwd
    config.pop("review_receipt_id", None)
    review_check = None
    if review_job:
        from app.mcp_proof import check_mcp_proof, PROOF_HEADER
        proof = request.headers.get(PROOF_HEADER, "") if request else ""
        if (
            caller_session_id != session_id
            or not check_mcp_proof(caller_session_id, proof)
            or target.get("role") not in {"worker", "full-cycle"}
            or target.get("is_orchestrator")
        ):
            return JSONResponse({"error": "review_requester_forbidden"}, status_code=403)
        if (
            not receipt
            or receipt.get("verification_kind")
            or receipt["session_id"] != session_id
            or receipt["scope"] != scope
        ):
            return JSONResponse(
                {"error": "review_protocol_upgrade_required: reconnect MCP before requesting review"},
                status_code=409,
            )
        if config.get("success_file") != receipt["artifact_path"]:
            return JSONResponse({"error": "review_artifact_mismatch"}, status_code=409)
        review_check = {
            "receipt_id": req.receipt_id,
            "session_id": session_id,
            "scope": scope,
            "task_id": str(target.get("task_id") or ""),
            "success_file": config.get("success_file"),
            "command": config.get("command"),
        }
        config.update(review_receipt_id=req.receipt_id)
    result = await bg_manager.create(
        job_type=req.type, config=config, message=req.message,
        target_session_id=session_id, target_name=name, target_scope=scope,
        created_by=str(target.get("name") or name) if review_job else req.created_by,
        timeout_seconds=req.timeout_seconds,
        creator_session_id=creator_session_id,
        idempotency_key=idempotency_key,
        target_session=target,
        review_check=review_check,
    )
    if result.get("error"):
        status_code = result.pop(
            "_http_status",
            409 if result.get("error") == "IDEMPOTENCY_CONFLICT" else 400,
        )
        return JSONResponse(result, status_code=status_code)
    return result


@router.get("/jobs")
async def bg_job_list(scope: str = "", session_id: str = ""):
    from app.bg_jobs import _run_db_with_lock_retry
    from app.db import bg_get_jobs

    return await _run_db_with_lock_retry(
        bg_get_jobs,
        scope=scope or None,
        session_id=session_id or None,
        op_name="bg_get_jobs",
    )


@router.delete("/jobs/{job_id}")
async def bg_job_cancel(job_id: str):
    from app.bg_jobs import bg_manager
    result = await bg_manager.cancel(job_id)
    if result.get("error"):
        return JSONResponse(result, status_code=404)
    return result
