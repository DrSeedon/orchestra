"""Pulse has no internal-token, agent, or unauthenticated development mode."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app import pulse
from app.auth import require_operator_csrf, require_operator_session


def owner(request: Request):
    if any(h in request.headers for h in ("authorization", "x-orchestra-session-id", "x-orchestra-mcp-proof")):
        raise HTTPException(403, "pulse_owner_required")
    try:
        require_operator_session(request)
    except HTTPException as error:
        raise HTTPException(403, "pulse_owner_required") from error
    if request.method in ("PUT", "POST"):
        require_operator_csrf(request)


router = APIRouter(prefix="/api/pulse", dependencies=[Depends(owner)], tags=["pulse"])
Clock = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.:-]+$")]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class QuietHours(StrictBody):
    timezone: str = Field(min_length=1, max_length=80)
    start: Clock
    end: Clock


class Policy(StrictBody):
    state: Literal["shadow", "disabled", "enabled"]
    mode: Literal["watch", "drive"] | None = None
    target_session_id: Identifier | None = None
    source_id: Identifier | None = None
    quiet_hours: QuietHours | None = None
    wake_cap_24h: int = Field(default=6, ge=0, le=10000)
    token_cap_24h: int = Field(default=0, ge=0)
    probe_interval_s: int = Field(default=600, ge=90, le=86400)


class Approval(StrictBody):
    stable_id: Identifier
    task_revision: Identifier


class Acceptance(StrictBody):
    objective_id: Identifier
    milestone_id: Identifier
    digest: str = Field(pattern=r"^[A-Fa-f0-9]{64}$")
    run_id: Identifier | Literal[""] = ""


def _change(action, project_id, **kwargs):
    try:
        return action(project_id, **kwargs)
    except ValueError as exc:
        status = 422 if str(exc) in ("invalid_timezone", "unknown_pulse_source") else 409
        raise HTTPException(status, str(exc)) from exc


@router.get("/{project_id}")
def get(project_id: str, scope: str | None = None):
    return pulse.status(project_id, scope=scope if project_id == "current" else None)


@router.put("/{project_id}")
def put(project_id: str, body: Policy):
    _change(pulse.configure, project_id, **body.model_dump(exclude_unset=True))
    return pulse.status(project_id)


@router.post("/{project_id}/pause")
def pause(project_id: str):
    _change(pulse.pause, project_id)
    return pulse.status(project_id)


@router.post("/{project_id}/resume")
def resume(project_id: str):
    previous = _change(pulse.resume, project_id)
    return {**pulse.status(project_id), "previous_pause_reason": previous}


@router.post("/{project_id}/approve-task")
def approve_task(project_id: str, body: Approval):
    _change(pulse.approve_task, project_id, **body.model_dump())
    return pulse.status(project_id)


@router.post("/{project_id}/accept")
def accept(project_id: str, body: Acceptance):
    return _change(pulse.accept, project_id, **body.model_dump())
