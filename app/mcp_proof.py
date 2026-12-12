"""Bind an HTTP callback to one MCP process.

Closes the EASY path: one curl with the shared INTERNAL_TOKEN and a spoofed
X-Orchestra-Session-Id. That hole bypassed both acceptance_command (#240)
and waive_diff_budget (#250).

Does NOT close an agent with bash: read ~/.orchestra/mcp-config,
CODEX_HOME/*/config.toml, /proc/<mcp>/environ, UPDATE data/orchestra.db,
or rewrite this file. Against an executor who bypasses on purpose there is
no defense — they have a shell as kesha with full sudo. bash/curl/SQL
stay out of the model. Same wording as `_acceptance_command_from_caller`.

The proof is derived from the server's existing INTERNAL_TOKEN and the session
id. Configuration may be rebuilt while that process is still serving a live
turn, and adopted processes keep working across server generations. The proof
is still passed only in the MCP process env; a clean channel needs this secret,
and we do not pretend X-Orchestra-Session-Id is one.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import Request

PROOF_ENV = "ORCHESTRA_MCP_PROOF"
PROOF_HEADER = "x-orchestra-mcp-proof"
ACP_MCP_TOKEN_HEADER = "x-orchestra-acp-mcp-token"
ACP_MCP_TOKEN_ENV = "ORCHESTRA_ACP_MCP_TOKEN"
WORKFLOW_ID_HEADER = "x-orchestra-workflow-run-id"
WORKFLOW_TOKEN_HEADER = "x-orchestra-workflow-token"
ORCHESTRA_ORCHESTRATOR = "Orchestra-orchestrator"
ORCHESTRA_SCOPE = str(Path(__file__).resolve().parents[1])


class AmbiguousScopeError(ValueError):
    """Raised when a short scope slug matches multiple project scopes."""

    def __init__(self, selector: str, candidates: list[str]) -> None:
        self.selector = selector
        self.candidates = sorted(candidates)
        super().__init__(
            f"ambiguous scope '{selector}'; specify an exact path or unique project slug "
            f"(candidates: {', '.join(self.candidates)})"
        )


def _same_scope(a: str, b: str) -> bool:
    sa = (a or "").strip().rstrip("/")
    sb = (b or "").strip().rstrip("/")
    if not sa or not sb:
        return False
    return sa == sb or os.path.realpath(sa) == os.path.realpath(sb)


def issue_mcp_proof(session_id: str) -> str:
    """Derive the session proof from the server secret, not process state."""
    sid = (session_id or "").strip()
    secret = os.environ.get("INTERNAL_TOKEN", "")
    if not sid or not secret:
        return ""
    return hmac.new(
        secret.encode(), f"mcp-proof:{sid}".encode(), hashlib.sha256,
    ).hexdigest()


def check_mcp_proof(session_id: str, presented: str) -> bool:
    expected = issue_mcp_proof(session_id)
    got = (presented or "").strip()
    if not expected or not got or len(expected) != len(got):
        return False
    return hmac.compare_digest(expected, got)


def issue_workflow_token(run_id: str, parent_session_id: str) -> str:
    secret = os.environ.get("INTERNAL_TOKEN", "")
    if not secret or not run_id or not parent_session_id:
        return ""
    return hmac.new(secret.encode(), f"wf-run:{run_id}:{parent_session_id}".encode(), hashlib.sha256).hexdigest()


def orchestrator_principal(request: Request) -> str:
    """Authenticated accepting actor; never copied from a request-body claim."""
    from app.auth import validate_session
    from app.db import get_session
    from app.diff_budget import may_waive_diff_budget

    if validate_session(request.cookies.get("session", "")):
        return "owner"
    session_id = request.headers.get("x-orchestra-session-id", "").strip()
    presented = request.headers.get(PROOF_HEADER, "").strip()
    if not check_mcp_proof(session_id, presented):
        return ""
    row = get_session(session_id)
    if not row:
        return ""
    permitted = may_waive_diff_budget(
        caller_role=str(row.get("role") or ""),
        caller_is_orchestrator=bool(row.get("is_orchestrator")),
    )

    return session_id if permitted else ""


def caller_may_use_orchestrator_privilege(request: Request) -> bool:
    return bool(orchestrator_principal(request))


def work_acceptor_principal(request: Request, target: dict, target_branch: str) -> str:
    """A full-cycle parent may accept its own child into its own non-main branch."""
    principal = orchestrator_principal(request)
    if principal:
        return principal
    from app.db import get_session
    sid = request.headers.get("x-orchestra-session-id", "").strip()
    if not check_mcp_proof(sid, request.headers.get(PROOF_HEADER, "")):
        return ""
    parent = get_session(sid) or {}
    branch = str(parent.get("branch") or "")
    if (parent.get("role") == "full-cycle" and target.get("parent_id") == sid
            and target.get("id") != sid and parent.get("scope") == target.get("scope")
            and branch and branch not in {"main", "master", parent.get("base_branch")}
            and target_branch == branch):
        return sid
    return ""


def _verified_live_mcp_caller(request: Request | None) -> tuple[bool, dict | None]:
    """Return (has_mcp_headers, live_caller_row_or_None)."""
    if request is None:
        return False, None
    session_id = request.headers.get("x-orchestra-session-id", "").strip()
    presented = request.headers.get(PROOF_HEADER, "").strip()
    if not session_id and not presented:
        return False, None
    if not session_id or not check_mcp_proof(session_id, presented):
        return True, None
    from app.db import get_session

    row = get_session(session_id)
    if not row or row.get("status") == "archived":
        return True, None
    return True, row


def is_root_orchestra_orchestrator(request: Request | None) -> bool:
    """Verify request comes from the live root Orchestra-orchestrator MCP session."""
    has_headers, row = _verified_live_mcp_caller(request)
    if not has_headers or row is None:
        return False
    if str(row.get("role") or "") != "orchestrator":
        return False
    if int(row.get("is_orchestrator") or 0) != 1:
        return False
    if str(row.get("parent_id") or "").strip():
        return False
    if str(row.get("parent_name") or "").strip():
        return False
    if str(row.get("name") or "") != ORCHESTRA_ORCHESTRATOR:
        return False
    return _same_scope(str(row.get("scope") or ""), ORCHESTRA_SCOPE)


def _known_project_entries() -> list[dict[str, object]]:
    """Collect known (scope, exact_keys, secondary_keys) from catalog, tm_projects and live sessions."""
    by_scope: dict[str, dict[str, set[str]]] = {}

    def add(scope: str, *, exact: list[str] | None = None, secondary: list[str] | None = None) -> None:
        norm = str(scope or "").strip().rstrip("/")
        if not norm:
            return
        bucket = by_scope.setdefault(norm, {"exact": set(), "secondary": set()})
        base = Path(norm).name
        if base:
            bucket["secondary"].add(base)
        for item in exact or ():
            val = str(item or "").strip()
            if val:
                bucket["exact"].add(val)
        for item in secondary or ():
            val = str(item or "").strip()
            if val:
                bucket["secondary"].add(val)

    try:
        from app.project_catalog import CatalogError, catalog, configured_scopes

        try:
            cat = catalog()
            for project in cat.projects:
                if project.scope:
                    add(
                        project.scope,
                        exact=[project.tag, project.name],
                        secondary=[project.write_namespace, *project.namespaces.keys()],
                    )
        except CatalogError:
            pass
        try:
            for scope_path in configured_scopes(ORCHESTRA_SCOPE):
                add(scope_path)
        except CatalogError:
            pass
    except Exception:
        pass

    try:
        from app import db

        with db._conn() as conn:
            for row in conn.execute(
                "SELECT id, name, scope, canonical_id FROM tm_projects "
                "WHERE scope IS NOT NULL AND TRIM(scope) != ''"
            ).fetchall():
                add(
                    row["scope"],
                    exact=[row["id"], row["name"], row["canonical_id"] or ""],
                )
            for row in conn.execute(
                "SELECT DISTINCT scope FROM sessions "
                "WHERE status != 'archived' AND scope IS NOT NULL AND TRIM(scope) != ''"
            ).fetchall():
                add(row["scope"])
    except Exception:
        pass

    return [
        {"scope": scope, "exact": keys["exact"], "secondary": keys["secondary"]}
        for scope, keys in by_scope.items()
    ]


def resolve_scope_selector(raw_scope: str) -> str:
    """Resolve an absolute scope path or short project slug/name via project catalog.

    Raises AmbiguousScopeError when a short slug matches multiple distinct scopes.
    """
    needle = str(raw_scope or "").strip().rstrip("/")
    if not needle:
        return ""
    if needle.startswith("/"):
        return needle

    needle_cf = needle.casefold()
    entries = _known_project_entries()

    tier1: set[str] = set()
    tier2: set[str] = set()
    tier3: set[str] = set()

    for entry in entries:
        scope = str(entry["scope"])
        exact_vals = {v.casefold() for v in entry["exact"]}  # type: ignore[union-attr]
        sec_vals = {v.casefold() for v in entry["secondary"]}  # type: ignore[union-attr]
        if needle_cf in exact_vals:
            tier1.add(scope)
        if needle_cf in sec_vals:
            tier2.add(scope)
        if len(needle_cf) >= 2:
            all_vals = exact_vals | sec_vals
            if any(
                val.startswith(needle_cf + "-")
                or val.startswith(needle_cf + "_")
                or val.startswith(needle_cf + " ")
                or val.startswith(needle_cf)
                for val in all_vals
            ):
                tier3.add(scope)

    for tier in (tier1, tier2, tier3):
        if len(tier) == 1:
            return next(iter(tier))
        if len(tier) > 1:
            raise AmbiguousScopeError(needle, sorted(tier))

    return needle


def resolve_and_authorize_scope(
    request: Request | None,
    raw_scope: str | None,
) -> tuple[str, int, dict | None]:
    """Resolve target scope and enforce cross-scope authorization.

    Returns (resolved_scope, status_code, error_payload_or_None).
    When error_payload is None, status_code is 200 and resolved_scope is authorized.
    """
    has_headers, caller = _verified_live_mcp_caller(request)
    if has_headers and caller is None:
        return "", 403, {
            "error": "cross_scope_forbidden: invalid or missing MCP proof",
            "code": "cross_scope_forbidden",
        }

    is_root = is_root_orchestra_orchestrator(request) if has_headers else False
    caller_scope = str(caller.get("scope") or "").strip().rstrip("/") if caller else ""

    raw = str(raw_scope or "").strip().rstrip("/")

    # Non-root MCP caller must never enumerate other projects' candidates.
    if has_headers and not is_root:
        if not raw:
            return "", 403, {
                "error": (
                    f"cross_scope_forbidden: caller in scope '{caller_scope}' "
                    "cannot access all scopes"
                ),
                "code": "cross_scope_forbidden",
            }
        if _same_scope(caller_scope, raw):
            return raw, 200, None
        try:
            resolved = resolve_scope_selector(raw)
        except AmbiguousScopeError:
            return "", 403, {
                "error": (
                    f"cross_scope_forbidden: caller in scope '{caller_scope}' "
                    f"is not authorized to access scope '{raw}'"
                ),
                "code": "cross_scope_forbidden",
            }
        if _same_scope(caller_scope, resolved):
            return resolved, 200, None
        return "", 403, {
            "error": (
                f"cross_scope_forbidden: caller in scope '{caller_scope}' "
                f"is not authorized to access scope '{resolved}'"
            ),
            "code": "cross_scope_forbidden",
        }

    # Owner UI (no MCP headers) or verified root Orchestra-orchestrator:
    if not raw:
        return "", 200, None
    try:
        resolved = resolve_scope_selector(raw)
    except AmbiguousScopeError as exc:
        return "", 400, {
            "error": str(exc),
            "code": "ambiguous_scope",
            "candidates": exc.candidates,
        }
    return resolved, 200, None
