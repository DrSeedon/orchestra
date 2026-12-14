"""Read-only owner-authenticated declarative UI widget slots for private overlays."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.auth import is_auth_enabled, is_owner_mode, require_operator_session
from app.overlay import SUPPORTED_SCHEMA_VERSION, overlay_public_status, overlay_widgets

router = APIRouter(prefix="/api/overlay", tags=["overlay"])


def _require_owner(request: Request) -> None:
    if request.headers.get("x-orchestra-session-id"):
        raise HTTPException(status_code=403, detail="owner session required")
    if not is_owner_mode():
        raise HTTPException(status_code=403, detail="owner mode required")
    if is_auth_enabled():
        require_operator_session(request)


@router.get("/widgets")
def get_overlay_widgets(request: Request) -> dict:
    """Return validated declarative overlay widget descriptors and fail-safe health status."""
    _require_owner(request)
    return {
        "schema_version": SUPPORTED_SCHEMA_VERSION,
        "widgets": overlay_widgets(),
        "status": overlay_public_status(),
    }
