"""Session-proof-only verification of the caller's own assignment or direct child."""

import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import task_verification as verification
from app.auth import check_internal_token
from app.mcp_proof import PROOF_HEADER, check_mcp_proof
from app.work_review import ReviewBudgetError

router = APIRouter(prefix="/api/task-verifications", tags=["task-verifications"])
logger = logging.getLogger(__name__)


class VerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    worker: str = Field(default="", max_length=128)
    submit: bool = False
    retry_of: str = Field(default="", pattern=r"^[a-f0-9]{32}$")


def _actor(request):
    sid = request.headers.get("x-orchestra-session-id", "").strip()
    if (not check_internal_token(request.headers.get("authorization", ""))
            or not sid or not check_mcp_proof(sid, request.headers.get(PROOF_HEADER, ""))):
        raise HTTPException(403, "verification_forbidden")
    return sid


async def _response(operation):
    try:
        return await operation
    except (verification.Refused, ReviewBudgetError) as error:
        raise HTTPException(getattr(error, "status", 409), error.code) from None
    except Exception as error:
        logger.warning("Verification unavailable (%s)", type(error).__name__)
        raise HTTPException(409, "verification_unavailable") from None


@router.post("")
async def start(request: Request):
    actor = _actor(request)
    try:
        body = VerifyRequest.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, "invalid_verification_request") from None
    return await _response(verification.start(actor, body.worker, body.submit, body.retry_of))


@router.get("/{operation_id}")
async def status(operation_id: str, request: Request):
    actor = _actor(request)
    if not re.fullmatch("[a-f0-9]{32}", operation_id):
        raise HTTPException(404, "verification_unavailable")
    return await _response(asyncio.to_thread(verification.read, actor, operation_id))
