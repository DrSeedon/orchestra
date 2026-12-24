"""Exercise the goal writer, oracle and completion ledger together, entirely offline."""
import asyncio
from contextlib import contextmanager
import json
import subprocess
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from app import db, mailbox, mcp_proof, mcp_stdio as mcp, task_verification, tm
from app.routes.task_verification import router as verification_router
from app.routes.tm import router as task_router
from app.task_runtime import TaskRuntime, task_runtime_mode
from app.task_store import TaskStore


CHECK = "from feature import value\n\ndef test_value():\n    assert value == 2\n"


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()


def row(sql):
    with db._conn() as conn:
        return dict(conn.execute(sql).fetchone())


@contextmanager
def refused(status, code=None):
    with pytest.raises(mcp.ApiToolError) as error:
        yield
    assert error.value.status == status
    if code:
        assert error.value.message == code


def caller(monkeypatch, name):
    monkeypatch.setattr(mcp, "ROLE", "worker" if name == "child" else "orchestrator")
    monkeypatch.setattr(mcp, "SESSION_ID", name)
    monkeypatch.setattr(mcp, "_MCP_PROOF", mcp_proof.issue_mcp_proof(name))


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("ORCHESTRA_GOAL_V2_WRITES", "1")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("version: 1\nprojects: []\n")
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(catalog))
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "projection.db")
    db.init_db()
    repo, tasks = tmp_path / "repo", tmp_path / "tasks"
    for root in repo, tasks:
        root.mkdir()
        git(root, "init", "-b", "main")
        git(root, "config", "user.name", "Test")
        git(root, "config", "user.email", "test@example.invalid")
    store = TaskStore(tasks, origin="V")
    store.initialize()
    with db._conn() as conn:
        tm.ensure_project(conn, "sample", scope=str(repo))
        conn.execute("""INSERT INTO sessions(id,name,scope,cwd,model,status,created_at,role,is_orchestrator)
                        VALUES ('parent','parent',?,?,'test','idle','now','orchestrator',1)""",
                     (str(repo), str(repo)))

    # Only replace network delivery and external agent wakes. MCP authentication,
    # durable inbox writes, verification and completion all use their real paths.
    api = FastAPI()
    api.include_router(task_router)
    api.include_router(verification_router)
    monkeypatch.setattr(mcp, "_transport_options", lambda path: {"transport": httpx.ASGITransport(app=api)})
    monkeypatch.setattr(mcp, "ORCHESTRA_URL", "http://test.invalid")
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic")
    monkeypatch.setattr(mcp, "_INTERNAL_TOKEN", "synthetic")
    monkeypatch.setattr(mcp, "SCOPE", str(repo))
    monkeypatch.setattr(mailbox, "wake_recipient", AsyncMock())
    caller(monkeypatch, "parent")
    with task_runtime_mode(TaskRuntime(store, db.DB_PATH)):
        yield repo, store


async def bind(project, *, pinned):
    repo, store = project
    (repo / "feature.py").write_text("value = 1\n")
    if pinned:
        (repo / "test_value.py").write_text(CHECK)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    created = json.loads(await mcp.task_create(
        "Change value", project="sample", accept_criterion="Return two",
        accept_command=".venv/bin/pytest -q test_value.py", request_key="create",
    ))
    ref = created["par"]
    contract = store.get("sample", ref)["acceptance"]
    assert contract["version"] == 2 and contract["base_sha"] == git(repo, "rev-parse", "HEAD")
    assert contract["absent_at_base"] == ([] if pinned else ["test_value.py"])
    if pinned:
        assert contract["pinned_inputs"] == {"test_value.py": git(repo, "rev-parse", "HEAD:test_value.py")}

    child = repo.parent / "child"
    git(repo, "worktree", "add", "-b", "topic", str(child))
    with db._conn() as conn:
        conn.execute("""INSERT INTO sessions(id,name,scope,cwd,model,status,created_at,role,parent_id,
                        parent_name,branch,worktree_path) VALUES ('child','child',?,?,'test','idle',
                        'now','worker','parent','parent','topic',?)""", (str(repo), str(child), str(child)))
    tm.bind_task_to_session(str(repo), "child", ref, expected_parent="parent", current_branch="topic")
    if not pinned:
        (child / "test_value.py").write_text(CHECK)
    (child / "feature.py").write_text("value = 2\n")
    git(child, "add", ".")
    git(child, "commit", "-m", "candidate")
    return ref, child


async def verify(*, submit):
    started = json.loads(await mcp.verify_task(worker="child" if submit else "", submit=submit))
    assert started["kind"] == ("gate_verify" if submit else "advisory_check")
    await asyncio.gather(*task_verification._RUNNING)
    key = started["operation_id"]
    finished = json.loads(await mcp.verify_task(operation_id=key))
    assert finished["state"] == "completed" and not finished["stale"]
    result = finished["result"]
    assert (result["base_status"], result["base_exit_code"]) == ("failed", 1)
    assert (result["candidate_status"], result["exit_code"]) == ("passed", 0)
    assert result["status"] == "passed" and result["evidence"] == "red_green"
    return key, result["provenance"]


@pytest.mark.asyncio
async def test_verified_close_requires_current_submission_and_replays_once(project, monkeypatch):
    _, store = project
    ref, child = await bind(project, pinned=True)
    before = store.head
    with monkeypatch.context() as worker:
        caller(worker, "child")
        with refused(403, "verification_forbidden"):
            await mcp.verify_task(submit=True)
        advisory, source = await verify(submit=False)
        assert source == "pinned"
    with refused(409, "submitted_gate_required"):
        await mcp.complete_task(ref, "verified", advisory, "advisory")
    proof, source = await verify(submit=True)
    assert source == "pinned" and proof != advisory
    assert row("SELECT count(*) AS n FROM task_completions")["n"] == 0

    # Force a real Git commit failure after the SQLite intent becomes durable.
    git(project[0], "merge", "--ff-only", "topic")
    with monkeypatch.context() as failure:
        failure.setenv("GIT_AUTHOR_DATE", "invalid-date")
        with refused(409):
            await mcp.complete_task(ref, "verified", proof, "first")
    pending = row("SELECT * FROM task_completions")
    assert pending["applied_at"] is None and pending["evidence_id"] == proof
    assert store.head == before

    (child / "feature.py").write_text("value = 1 + 1\n")
    with refused(409, "clean_committed_candidate_required"):
        await mcp.verify_task(worker="child", submit=True)
    with refused(409, "clean_committed_candidate_required"):
        await mcp.complete_task(ref, "verified", proof, "first")
    git(child, "commit", "-am", "another candidate")
    stale = json.loads(await mcp.verify_task(operation_id=proof))
    assert stale["stale"] and "result" not in stale
    with refused(409, "verification_stale"):
        await mcp.complete_task(ref, "verified", proof, "first")
    assert store.head == before
    assert row("SELECT status FROM review_receipts WHERE subject_kind='task_run'")["status"] == "requested"

    current, source = await verify(submit=True)
    assert current != proof and source == "pinned"
    with refused(409):
        await mcp.complete_task(ref, "verified", current, "first")
    git(project[0], "merge", "--ff-only", "topic")
    result = await mcp.complete_task(ref, "verified", current, "second")
    assert result["status"] == "done" and result["evidence_id"] == current
    assert await mcp.complete_task(ref, "verified", current, "second") == result
    assert git(store.root, "rev-list", "--count", before + "..HEAD") == "1"
    record = store.get("sample", ref)
    assert record["status"] == "done" and record["evidence_refs"] == [result["operation_id"]]
    run = row("SELECT * FROM review_receipts WHERE subject_kind='task_run'")
    assert run["status"] == "completed" and run["terminal_operation_id"] == result["operation_id"]
    assert row("SELECT status,worker_session_id FROM tm_tasks") == {"status": "done", "worker_session_id": None}


@pytest.mark.asyncio
async def test_author_only_red_green_cannot_verify(project):
    _, store = project
    ref, _ = await bind(project, pinned=False)
    before = store.head
    proof, source = await verify(submit=True)
    assert source == "author_tested"
    with refused(409, "independent_evidence_required"):
        await mcp.complete_task(ref, "verified", proof, "author")
    assert store.head == before and store.get("sample", ref)["status"] == "in_progress"
    assert row("SELECT count(*) AS n FROM task_completions")["n"] == 0


@pytest.mark.asyncio
async def test_verified_proof_cannot_override_current_authority(project):
    _, store = project
    ref, _ = await bind(project, pinned=True)
    proof, _ = await verify(submit=True)
    before = store.head
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET parent_id='other' WHERE id='child'")
    with refused(403):
        await mcp.complete_task(ref, "verified", proof, "parent-changed")
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET parent_id='parent' WHERE id='child'")
        conn.execute("INSERT INTO tm_task_reservations SELECT id,'other','complete','child','now' FROM tm_tasks")
    with refused(409):
        await mcp.complete_task(ref, "verified", proof, "reserved")
    assert store.head == before
    assert row("SELECT count(*) AS n FROM task_completions")["n"] == 0
