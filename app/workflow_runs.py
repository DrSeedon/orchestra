"""Server-owned workflow state, independent of the lifetime of the parent turn."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import weakref
from contextlib import nullcontext
from pathlib import Path

from app import db, workflow_candidates
from app.deps import manager
from app.mcp_proof import issue_workflow_token
from app.runner.spool import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
PYTHON = str(ROOT / ".venv/bin/python")
logger = logging.getLogger(__name__)
_locks = weakref.WeakValueDictionary()


def council_source():
    from app.restart_drain import _code_rev

    source = (ROOT / ".orchestra/pipelines/default/workflows/council.py").read_bytes()
    revision = os.environ.get("ORCHESTRA_BUILD_REV") or _code_rev() or "unknown"
    return source.decode("utf-8"), dict(workflow="council", release_revision=revision,
                                        sha256=hashlib.sha256(source).hexdigest())


def lock(run_id):
    return _locks.setdefault(run_id, asyncio.Lock())


def directory(run_id: str) -> Path:
    from app.routes import bg

    if not re.fullmatch(r"wf-[0-9a-f]{10}", run_id):
        raise ValueError("bad workflow id")
    path = bg.WORKFLOW_RUNS_DIR / run_id
    if path.is_symlink():
        raise ValueError("bad workflow directory")
    return path


def _seal(run_id, file, record):
    secret = os.environ.get("INTERNAL_TOKEN", "")
    if not secret:
        raise PermissionError("workflow signing unavailable")
    data = json.dumps(record, sort_keys=True, allow_nan=False)
    return hmac.digest(secret.encode(), f"wf-registry:{run_id}:{file}:{data}".encode(), "sha256").hex()


def save(run_id, file, record):
    atomic_write_json(directory(run_id) / file, {**record, "seal": _seal(run_id, file, record)})


def read(run_id, file="state.json"):
    record = json.loads((directory(run_id) / file).read_text())
    if not isinstance(record, dict):
        raise ValueError("invalid workflow registry")
    seal = record.pop("seal", "")
    if not hmac.compare_digest(seal, _seal(run_id, file, record)):
        raise PermissionError("workflow registry changed")
    return record


def active(run_id):
    state = read(run_id)
    if state["status"] != "active" or state["run_id"] != run_id:
        raise PermissionError("inactive workflow")
    job = db.bg_get_job(state["bg_job_id"])
    if not job or job["status"] != "active" or job["target_session_id"] != state["parent_session_id"]:
        raise PermissionError("inactive workflow job")
    return state


def workers(run_id):
    return read(run_id, "workers.json")["workers"]


def intent(req):
    from app.routes.tm import GoalFields

    # Keep the exact pre-goal / pre-template JSON for retries against an existing roster.
    excluded = set(GoalFields.model_fields.keys() - req.goal_fields().keys())
    if not (getattr(req, "template", "") or "").strip():
        excluded.add("template")
    return hashlib.sha256(req.model_dump_json(exclude=excluded).encode()).hexdigest()


def register(run, session, req):
    run_id = run["run_id"]
    roster = workers(run_id)
    roster[req.name] = {
        "name": req.name, "session_id": session.id, "scope": run["scope"],
        "keep_branch": req.keep_branch, "initial_delivery_id": req.initial_delivery_id,
        "model": req.model, "branch": session.branch, "intent": intent(req),
    }
    if session.task_id:
        with db._conn() as connection:
            worker = roster[req.name]
            worker["assignment"] = workflow_candidates.assignment(connection, run, worker)
    save(run_id, "workers.json", {"workers": roster})
    db.kv_set(f"workflow_child:{session.id}", run_id)


def member(run, name):
    worker = workers(run["run_id"])[name]
    if (worker["scope"] != run["scope"] or worker["name"] != name
            or manager.get_session_id(name, run["scope"]) != worker["session_id"]):
        raise PermissionError("not a workflow worker")
    return worker


def runner_command(run_id, job_id):
    run = active(run_id)
    if run["bg_job_id"] != job_id:
        raise PermissionError("wrong workflow job")
    folder = str(directory(run_id))
    env = {
        "ORCHESTRA_URL": os.environ.get("ORCHESTRA_URL", "http://127.0.0.1:8888"),
        "ORCHESTRA_WORKFLOW_RUN_ID": run_id,
        "ORCHESTRA_WORKFLOW_TOKEN": issue_workflow_token(run_id, run["parent_session_id"]),
        "ORCHESTRA_WORKFLOW_RUN_DIR": folder,
        "ORCHESTRA_WORKFLOW_PARENT_SESSION_ID": run["parent_session_id"],
        "ORCHESTRA_WORKFLOW_PARENT_NAME": run["parent_name"],
        "ORCHESTRA_WORKFLOW_SCOPE": run["scope"],
    }
    bootstrap = (
        "import os,sys; os.execve(sys.argv[1], sys.argv[1:], "
        f"{{key:os.environ[key] for key in {tuple(env)!r}}})"
    )
    return [PYTHON, "-I", "-S", "-c", bootstrap, PYTHON, "-m", "app.workflow_runner", folder], env


def restart_pending(session_id, *, connection=None):
    """Startup publishes idle before the staggered wake, then retires the cut at submit."""
    live = manager.get(session_id)
    if live and (live.status == "interrupted" or live._restart_cut_pending
                 or (live.status == "running" and live._restart_recovery_turn)):
        return True
    with nullcontext(connection) if connection is not None else db._conn() as connection:
        return bool(connection.execute(
            """SELECT EXISTS(SELECT 1 FROM sessions WHERE id=? AND status='interrupted')
                OR EXISTS(SELECT 1 FROM restart_cut_turns WHERE session_id=?)
                OR EXISTS(SELECT 1 FROM restart_inbox WHERE session_id=?
                          AND delivered_at IS NULL AND failed_at IS NULL)
                OR EXISTS(SELECT 1 FROM message_deliveries WHERE target_session_id=?
                          AND state IN ('QUEUED','PREPARING','DISPATCHING','WAITING_QUOTA','WAITING_NEXT_TURN')
                          AND json_extract(origin_detail,'$.subtype') IN ('restart','restart_wake','tg_restart_inbox'))""",
            (session_id,) * 4,
        ).fetchone()[0])


def cancel_pending(run, worker):
    from app import initial_deliveries, message_deliveries

    with db._conn() as connection:
        initial = connection.execute(
            "SELECT delivery_id FROM initial_deliveries WHERE session_id=? AND delivery_id=? "
            "AND state IN ('QUEUED','WAITING_QUOTA')",
            (worker["session_id"], worker["initial_delivery_id"]),
        ).fetchone()
        messages = connection.execute(
            "SELECT delivery_id FROM message_deliveries WHERE target_session_id=? AND source_principal=? "
            "AND state IN ('QUEUED','WAITING_QUOTA')",
            (worker["session_id"], f"workflow:{run['run_id']}"),
        ).fetchall()
    if initial:
        initial_deliveries.cancel_initial_delivery(initial["delivery_id"], run["parent_session_id"])
    for row in messages:
        message_deliveries.cancel_message_delivery(row["delivery_id"], run["parent_session_id"])


def recover_candidate(run, worker):
    """Replay only the SDK's last validated result, including after grant expiry."""
    if not worker.get("assignment"):
        return
    path = directory(run["run_id"]) / f"candidate-{worker['initial_delivery_id']}.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return  # Failed or interrupted SDK turns publish no result.
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid candidate file")
        raw = stream.read(513)
    if len(raw) > 512:
        raise ValueError("invalid candidate size")
    claim = json.loads(raw)
    if not isinstance(claim, dict) or set(claim) != {"delivery_id", "result_sha256"}:
        raise ValueError("invalid candidate record")
    return workflow_candidates.preserve(run, worker, claim["delivery_id"], claim["result_sha256"])


async def cleanup_worker(run, worker):
    from app.routes.sessions import archive_session_checked, session_wip
    from app.workflow_sdk import clean_wip

    name, scope = worker["name"], run["scope"]
    if restart_pending(worker["session_id"]):
        logger.info("workflow keeping recovering worker: %s", name)
        return
    cancel_pending(run, worker)
    found = manager.get_by_name(name, scope)
    if not found or found.id != worker["session_id"]:
        return
    recover_candidate(run, worker)
    if found.loaded and found.status.value == "running":
        await manager.stop_worker(found.id)
    if not worker["keep_branch"] and clean_wip(await session_wip(name, scope)):
        result = await archive_session_checked(name, scope, force=False, expected_id=found.id)
        if not isinstance(result, dict) or not result.get("ok"):
            logger.warning("workflow archive refused: %s", name)


async def finish(run_id, job_id, status):
    async with lock(run_id):
        run = read(run_id)
        if run["bg_job_id"] != job_id or (run["status"] != "active" and not run.get("cleanup_pending")):
            return
        # Revoke callbacks first. A controller cut here must still allow the job's
        # terminal notification to resume cleanup using the signed roster.
        if run["status"] == "active":
            run.update(status=status, cleanup_pending=True)
            save(run_id, "state.json", run)
        roster = workers(run_id)
        for worker in roster.values():
            try:
                await cleanup_worker(run, worker)
            except Exception:
                logger.exception("workflow cleanup failed for %s/%s", run_id, worker["name"])
        run.pop("cleanup_pending")
        folder = directory(run_id)
        results_path = folder / "results.json"
        manifest_path = folder / "manifest.json"
        if not results_path.exists():
            result = dict(run, ok=False, error=run["status"], elapsed_s=None, phases=[], logs=[],
                          workers=list(roster.values()), results=[], output_truncated=False,
                          turns_total=None, turns_failed=None)
            if run.get("workflow") == "council":
                result["coverage_complete"] = False
            atomic_write_json(results_path, result)
            atomic_write_json(manifest_path, dict(result, finished=True, complete=False))
        elif not manifest_path.exists():
            loaded = json.loads(results_path.read_text(encoding="utf-8"))
            entries = loaded.get("results")
            is_entries_list = isinstance(entries, list)
            turns_total = len(entries) if is_entries_list else None
            turns_failed = (
                sum(1 for entry in entries if not entry.get("ok"))
                if is_entries_list and all(isinstance(entry, dict) for entry in entries)
                else None
            )
            manifest = dict(loaded, finished=True, complete=bool(loaded.get("ok")))
            manifest.setdefault("turns_total", turns_total)
            manifest.setdefault("turns_failed", turns_failed)
            atomic_write_json(manifest_path, manifest)
        save(run_id, "state.json", run)
