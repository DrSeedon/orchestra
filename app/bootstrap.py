"""Create a starter Git project and orchestrator for an empty session database."""

import asyncio
import logging
import os
import pwd
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app import db
from app.local_git import init_local_git, run_local_git
from app.models import DEFAULT_MODEL, backend_for_model, resolve_model

logger = logging.getLogger(__name__)

_DEFAULT_CLAUDE_MD = "# Project\n\nThis workspace was auto-created by Orchestra.\n"
_DEFAULT_SYSTEM_PROMPT = (
    "You are an AI orchestrator. Manage workers, delegate tasks, report results."
)


async def ensure_bootstrap() -> None:
    await asyncio.to_thread(_bootstrap)


def _workspace_parent() -> Path:
    parent = db.DB_PATH.parent.resolve()
    owner = os.geteuid()
    if parent.stat().st_uid != owner:
        raise RuntimeError(f"Bootstrap requires a database directory owned by the Orchestra user: {parent}")

    agent_user = os.environ.get("ORCHESTRA_AGENT_UID")
    if agent_user:
        try:
            agent_uid = int(agent_user) if agent_user.isdecimal() else pwd.getpwnam(agent_user).pw_uid
        except KeyError as exc:
            raise RuntimeError("Bootstrap could not resolve ORCHESTRA_AGENT_UID") from exc
        if agent_uid != owner:
            raise RuntimeError("Bootstrap requires Orchestra and its agents to run as the same user")
    return parent


def _bootstrap() -> None:
    workspace = None
    try:
        with db._conn() as connection:
            # Keep first startup serialized across processes, including session creation.
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM sessions LIMIT 1").fetchone():
                logger.info("Bootstrap: skipping, this database already has sessions")
                return

            model = resolve_model(os.environ.get("DEFAULT_MODEL", DEFAULT_MODEL))
            name = os.environ.get("BOOTSTRAP_ORCH_NAME", "orchestrator")
            workspace = Path(tempfile.mkdtemp(prefix="starter-project-", dir=_workspace_parent()))
            init_local_git(workspace)
            (workspace / "CLAUDE.md").write_text(_DEFAULT_CLAUDE_MD, encoding="utf-8")
            (workspace / ".gitignore").write_text(".claude/\n", encoding="utf-8")
            run_local_git(workspace, "add", "--", "CLAUDE.md", ".gitignore")
            run_local_git(workspace, "commit", "-m", "Initialize Orchestra starter project")

            db.save_session({
                "id": str(uuid.uuid4()),
                "name": name,
                "scope": str(workspace),
                "cwd": str(workspace),
                "model": model,
                "system_prompt": _DEFAULT_SYSTEM_PROMPT,
                "status": "idle",
                "session_id": None,
                "cost_usd": 0,
                "worktree_path": "",
                "branch": "",
                "is_orchestrator": 1,
                "role": "orchestrator",
                "color": "",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
                "backend_type": backend_for_model(model),
            }, _connection=connection)
    except Exception as exc:
        if workspace is not None:
            shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError(f"Orchestra bootstrap failed: {exc}") from exc

    logger.info("Bootstrap: created starter project %s and orchestrator %r", workspace, name)
