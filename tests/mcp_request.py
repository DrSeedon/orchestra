"""Synthetic, proof-bearing requests for direct calls to session routes."""

from uuid import uuid4

from starlette.requests import Request

from app import db, mcp_proof
from app.session import AgentSession


def verified_mcp_request(monkeypatch, scope: str) -> Request:
    db.init_db()
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic-route-test-token")
    caller_id = uuid4().hex
    caller = AgentSession(
        id=caller_id, name=f"request-caller-{caller_id}", scope=scope, cwd=scope,
        role="orchestrator",
    )
    db.save_session(caller._to_db_dict())
    return Request({
        "type": "http",
        "headers": [
            (b"x-orchestra-session-id", caller_id.encode()),
            (mcp_proof.PROOF_HEADER.encode(), mcp_proof.issue_mcp_proof(caller_id).encode()),
        ],
    })
