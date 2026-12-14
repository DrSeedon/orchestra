from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from app import timers
from app.routes.always_on import address, owned

router = APIRouter(prefix="/api/timers",tags=["timers"])


class TimerCreate(BaseModel):
    recipient: str
    scope: str
    body: str
    kind: str = "follow_up"
    delay_seconds: float | None = None
    due_at: float | str | None = None
    interval_seconds: float | None = None
    cron_expr: str = ""
    timezone_name: str = "UTC"
    max_fires: int | None = None
    cancel_on_sender: str = ""
    cancel_on_scope: str = ""
    cancel_on_owner_reply: bool = False
    idempotency_key: str


@router.post("")
def create(req: TimerCreate,request: Request):
    address(request,req.recipient,req.scope)
    try:
        return timers.set_timer(**req.model_dump())
    except timers.TimerPolicyError as error:
        raise HTTPException(400, str(error)) from error
    except (ValueError, KeyError, TypeError) as error:
        raise HTTPException(422, str(error)) from error


@router.get("")
def listing(request: Request,recipient: str | None=None,scope: str | None=None):
    recipient,scope = address(request,recipient,scope)
    return timers.list_timers(recipient,scope)


@router.post("/{timer_id}/cancel")
def cancel(timer_id: str,request: Request):
    owned(request,"timers",timer_id)
    return {"cancelled":timers.cancel_timer(timer_id)}
