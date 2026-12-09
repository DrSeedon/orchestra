"""HTTP adapter for durable merge operations."""

import asyncio
import hashlib
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.merge_operations import (
    accept_merge_operation,
    ensure_operation_runner,
    get_operation_record,
    operation_not_found_result,
    resolve_operation,
    acceptance_input_error,
)

router = APIRouter(prefix="/api/merge-operations", tags=["merge-operations"])
logger = logging.getLogger(__name__)


def _response(result: dict, status_code: int = 200) -> JSONResponse:
    top_error = (
        result.get("error")
        if status_code >= 400 or result.get("operation_state") in {"FAILED", "UNKNOWN"}
        else None
    )
    return JSONResponse(
        {"result": result, "error": top_error},
        status_code=status_code,
    )


@router.get("/capabilities")
async def merge_operation_capabilities():
    # `capability`/`schema_version` остаются на operation-v1: это контракт, по которому
    # СТАРЫЙ клиент узнаёт знакомый сервер. Про task-lifecycle-v2 новый клиент узнаёт из
    # `capabilities` + `merge_schema_version` — именно эту пару он и читает перед POST.
    return {
        "capability": "operation-v1",
        "schema_version": 1,
        "capabilities": ["operation-v1", "task-lifecycle-v2", "work-review-v2"],
        "merge_schema_version": 2,
    }


@router.post("")
async def create_merge_operation(req: dict, request: Request = None):
    from app.diff_budget import request_may_waive_diff_budget

    waive = bool(req.get("waive_diff_budget"))
    auto_archive = bool(req.get("auto_archive"))
    if auto_archive and (
        str(req.get("next_task_id") or "").strip()
        or str(req.get("task_outcome") or "").strip().lower() == "continue"
    ):
        return _response(
            {
                "operation_id": str(req.get("operation_id") or ""),
                "operation_state": "FAILED",
                "commit_point": "NOT_REACHED",
                "retryable": False,
                "error": {
                    "code": "INVALID_AUTO_ARCHIVE",
                    "message": "auto_archive cannot be combined with next_task_id or task_outcome='continue'",
                    "status": 400,
                    "retryable": False,
                },
            },
            400,
        )
    if waive and (request is None or not request_may_waive_diff_budget(request)):
        return _response(
            {
                "operation_state": "FAILED",
                "error": {
                    "code": "DIFF_BUDGET_WAIVE_FORBIDDEN",
                    "message": (
                        "waive_diff_budget is orchestrator-only; "
                        "the executor cannot skip the review ceiling"
                    ),
                },
            },
            403,
        )
    from app.mcp_proof import work_acceptor_principal
    from app.db import get_session_by_name
    target_session = get_session_by_name(str(req.get("name") or ""), str(req.get("scope") or "").rstrip("/")) if request is not None else None
    accepting_actor = work_acceptor_principal(request, target_session or {}, str(req.get("target") or (target_session or {}).get("base_branch") or "main")) if request is not None else ""
    explicit_task_id = str(req.get("task_id") or "").strip()
    if (
        explicit_task_id
        and target_session
        and not str(target_session.get("task_id") or "").strip()
        and str(target_session.get("branch") or "").startswith("adhoc-")
    ):
        if req.get("merge_schema_version") != 2 or str(req.get("task_outcome") or "") != "complete":
            return _response(
                {
                    "operation_state": "FAILED",
                    "error": {
                        "code": "TASK_LIFECYCLE_V2_REQUIRED",
                        "message": "Promoting adhoc work requires merge_schema_version=2 and task_outcome='complete'.",
                    },
                },
                400,
            )
        if not accepting_actor:
            return _response(
                {
                    "operation_state": "FAILED",
                    "error": {
                        "code": "WORK_ACCEPTANCE_REQUIRED",
                        "message": "Before promoting adhoc work, inspect worker_wip and provide its exact expected_head and an acceptance_note.",
                    },
                },
                409,
            )
        input_error = acceptance_input_error(
            str(req.get("expected_head") or ""), str(req.get("acceptance_note") or ""),
        )
        if input_error:
            return _response({"operation_state": "FAILED", "error": {
                "code": "WORK_ACCEPTANCE_REQUIRED", "message": input_error,
            }}, 409)
        from app.routes.sessions import switch_branch

        promotion = await switch_branch(
            str(req.get("name") or ""),
            {
                "scope": str(req.get("scope") or ""),
                "task_id": explicit_task_id,
                "promote_current": True,
            },
        )
        if not isinstance(promotion, dict) or not promotion.get("ok"):
            refreshed = get_session_by_name(
                str(req.get("name") or ""), str(req.get("scope") or "").rstrip("/"),
            )
            if str((refreshed or {}).get("task_id") or "").strip() == explicit_task_id:
                target_session = refreshed
            else:
                detail = (
                    str(promotion.get("error") or "adhoc work promotion failed")
                    if isinstance(promotion, dict)
                    else promotion.body.decode("utf-8", "replace")
                    if isinstance(promotion, JSONResponse)
                    else "adhoc work promotion returned no result"
                )
                return _response(
                    {
                        "operation_state": "FAILED",
                        "error": {"code": "ADHOC_PROMOTION_FAILED", "message": detail},
                        "next_action": {
                            "code": "INSPECT_ADHOC_WORK",
                            "message": "Inspect the worker branch and resolve the promotion refusal before retrying the merge.",
                        },
                    },
                    promotion.status_code if isinstance(promotion, JSONResponse) else 409,
                )
        else:
            target_session = get_session_by_name(
                str(req.get("name") or ""), str(req.get("scope") or "").rstrip("/"),
            )
    result, status_code = await accept_merge_operation(
        operation_id=str(req.get("operation_id") or ""),
        expected_head=str(req.get("expected_head") or ""),
        acceptance_note=str(req.get("acceptance_note") or ""),
        accepting_actor=accepting_actor,
        name=str(req.get("name") or ""),
        scope=str(req.get("scope") or ""),
        target=str(req.get("target") or ""),
        next_task_id=str(req.get("next_task_id") or ""),
        task_id=explicit_task_id,
        waive_diff_budget=waive,
        waived_by=str(req.get("waived_by") or ""),
        task_outcome=str(req.get("task_outcome") or ""),
        auto_archive=auto_archive,
        merge_schema_version=(
            int(req["merge_schema_version"])
            if req.get("merge_schema_version") is not None else None
        ),
    )
    completion_session_id = str(req.get("completion_session_id") or "")
    if (completion_session_id and result.get("operation_state") in {"PENDING", "RUNNING"}
            and not result.get("error")):
        from app.bg_jobs import bg_manager
        from app.db import get_session

        scope = str(req.get("scope") or "").rstrip("/")
        caller = await asyncio.to_thread(get_session, completion_session_id)
        if caller and caller["scope"].rstrip("/") == scope:
            try:
                job = await bg_manager.create(
                    job_type="merge", config={"operation_id": result["operation_id"]},
                    message=f"Merge requested for {req.get('name', '')} has an outcome.",
                    target_session_id=completion_session_id, target_name=caller["name"],
                    target_scope=scope, created_by=caller["name"],
                    timeout_seconds=86400,
                )
                if job.get("id"):
                    result = {**result, "completion": {"job_id": job["id"], "mode": "background"}}
                else:
                    logger.warning("merge completion watch not registered: %s", job.get("error"))
            except Exception:
                # The accepted merge remains valid; clients retain synchronous waiting
                # unless this response confirms a persisted completion job.
                logger.exception("merge completion watch registration failed")
    return _response(result, status_code)






@router.post("/{operation_id}/resolve")
async def resolve_merge_operation(operation_id: str, req: dict):
    result, status_code = await asyncio.to_thread(
        resolve_operation,
        operation_id,
        reason=str(req.get("reason") or ""),
        actor=str(req.get("actor") or ""),
    )
    return _response(result, status_code)


@router.get("/{operation_id}")
async def get_merge_operation(operation_id: str):
    record = await asyncio.to_thread(get_operation_record, operation_id)
    if not record:
        return _response(operation_not_found_result(operation_id), 404)
    if record["state"] == "PENDING":
        ensure_operation_runner(operation_id)
    return _response(record["result"])
