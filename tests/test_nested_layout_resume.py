"""Existing native sessions in a linked worktree of a nested source repository."""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import db, deps, orchestra_layout as layout
from app.bg_jobs import BgJobManager
from app.events import MessageProvenance
from app.manager import SessionManager
from app.prompting import load_worker_memory, refresh_worker_memory
from app.session import AgentSession
from app.session_state import TargetUnavailable


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def write_layout(repo, *paths):
    state = repo / ".orchestra"
    state.mkdir(exist_ok=True)
    (state / "layout.json").write_text(json.dumps({
        "schema_version": 1, "layout": ".orchestra", "managed_paths": paths,
    }))


def snapshot(*roots):
    # Include empty directories and all Git metadata (refs, index, stashes, excludes).
    return {p: p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for root in roots for p in root.rglob("*")}


STALE = "\n\n<worker-memory>STALE</worker-memory>"


@pytest.fixture
def nested(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    monkeypatch.setenv("ORCHESTRA_OVERLAY_DIR", "")
    scope = tmp_path / "project"
    workers = scope / ".orchestra/workers"
    workers.mkdir(parents=True)
    (workers / "lead.md").write_text("WRONG-PARENT")
    write_layout(scope, "workers")

    base = scope / "src"
    base.mkdir()
    git(base, "init", "-q", "-b", "main")
    git(base, "config", "user.name", "test")
    git(base, "config", "user.email", "test@example.invalid")
    (base / "source").write_text("initial")
    git(base, "add", "source")
    git(base, "commit", "-qm", "source")
    wt = tmp_path / "external"
    git(base, "worktree", "add", "-qb", "topic", str(wt))
    (base / "source").write_text("pending")
    (base / "untracked").write_text("pending")
    db.init_db()
    manager = SessionManager()
    monkeypatch.setattr(deps, "manager", manager)
    row = {
        "id": "target", "name": "lead", "scope": str(scope), "cwd": str(wt),
        "worktree_path": str(wt), "branch": "topic", "base_branch": "main",
        "model": "hub-gpt-6.3-astra", "backend_type": "codex", "session_id": "native",
        "parent_id": "parent", "parent_name": "parent", "is_orchestrator": True,
        "role": "sub-orchestrator", "pipeline": "default", "status": "idle",
        "system_prompt": "FULL OPERATOR PROMPT" + STALE, "prompt_overlay": "\n\nOVERLAY" + STALE,
        "cost_usd": 0, "color": "", "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    }
    return SimpleNamespace(scope=scope, base=base, wt=wt, manager=manager, row=row)


@pytest.fixture
def with_kb(nested):
    (nested.base / ".orchestra/tasks").mkdir(parents=True)
    state = nested.wt / ".orchestra"
    (state / "kb").mkdir(parents=True)
    (state / "kb/note.md").write_text("reference")
    git(nested.wt, "add", ".orchestra/kb")
    git(nested.wt, "commit", "-qm", "reference")
    (state / "private").mkdir()
    return nested


@pytest.fixture
def provider(monkeypatch):
    backend = SimpleNamespace(send=AsyncMock(), resume_failed=False)
    monkeypatch.setattr(AgentSession, "_ensure_backend", AsyncMock(return_value=backend))
    monkeypatch.setattr(AgentSession, "_turn_event_loop", AsyncMock())
    monkeypatch.setattr(AgentSession, "_notify_scope_running", AsyncMock())
    monkeypatch.setattr(BgJobManager, "_report_undelivered_job", AsyncMock())
    return backend


async def complete_job(case, backend):
    now = datetime.now(timezone.utc)
    db.bg_save_job({
        "id": "job", "type": "command", "message": "done",
        "config": json.dumps({"command": "echo 'unique result'", "pattern": "result"}),
        "target_session_id": "target", "target_name": "lead", "target_scope": str(case.scope),
        "created_by_name": "lead", "status": "active", "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat(), "trigger_at": None, "last_output": "",
    })
    jobs = BgJobManager()
    jobs.set_session_manager(case.manager)
    await jobs._trigger("job", "done", "lead", str(case.scope), "unique result")
    job = db.bg_get_job("job")
    assert job["status"] == "triggered", job["error"]
    backend.send.assert_awaited_once()
    sent = backend.send.await_args.args[0]
    assert sent.endswith("[Background job completed] done\n\nOutput (last 3000 chars):\nunique result")
    session = case.manager.sessions["target"]
    await session._listen_task
    await session._persist_task
    saved = db.get_session("target")
    for key in ("scope", "cwd", "worktree_path", "branch", "parent_id", "model",
                "backend_type", "session_id", "role"):
        assert getattr(session, key) == saved[key] == case.row[key]
    for text in (session.system_prompt, session._current_prompt, saved["system_prompt"], sent):
        assert "STALE" not in text and "WRONG-PARENT" not in text
    assert session.is_orchestrator
    if case.row["prompt_overlay"] is None:
        assert session.prompt_overlay is None
        assert session.system_prompt == "FULL OPERATOR PROMPT"
    else:
        assert session.prompt_overlay == "\n\nOVERLAY"
        assert "OVERLAY" in session.system_prompt
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["hub-gpt-6.3-astra", "gpt-6.3-astra"])
@pytest.mark.parametrize("mode", ["lazy", "startup", "operator", "fallback"])
async def test_resume_and_deliver_background_result(with_kb, provider, mode, model, monkeypatch):
    case = with_kb
    before = snapshot(case.scope, case.wt)
    case.row["model"] = model
    if mode == "operator":
        case.row["prompt_overlay"] = None
    db.save_session(case.row)
    if mode == "startup":
        await case.manager.auto_resume_all()
        assert "target" in case.manager.sessions
    if mode != "lazy":
        session = await case.manager.ensure_loaded_by_id("target")
        assert "STALE" not in session.system_prompt
        session._current_prompt += STALE
        session._prompt_injected = True
        session._temp_rules_fp = "outdated"
    if mode == "fallback":
        rebuild = Mock(side_effect=ValueError("broken role"))
        monkeypatch.setattr(case.manager, "assemble_prompt", rebuild)
    sent = await complete_job(case, provider)
    if mode != "lazy":
        assert "(no current personal memory)" in sent
    if mode == "fallback":
        rebuild.assert_called_once()
    assert snapshot(case.scope, case.wt) == before


@pytest.mark.asyncio
async def test_nested_source_only(nested, provider):
    before = snapshot(nested.scope, nested.wt)
    db.save_session(nested.row)
    await complete_job(nested, provider)
    assert snapshot(nested.scope, nested.wt) == before


def test_public_calls_and_spawn_assembly_stay_strict(with_kb):
    case = with_kb
    scope, wt = str(case.scope), str(case.wt)
    before = snapshot(case.scope, case.wt)
    for operation in (
        lambda: load_worker_memory("lead", "sub-orchestrator", scope, wt, True),
        lambda: refresh_worker_memory("ROLE", "lead", "sub-orchestrator", scope, wt,
                                      allow_absent_project=True),
        lambda: case.manager.assemble_prompt(
            pipeline="default", role="sub-orchestrator", is_orch=True, name="lead",
            scope=scope, repository_path=wt, owned_dirs=[], branch="topic",
            stored_overlay="", old_prompt="",
        ),
    ):
        with pytest.raises(layout.LayoutMigrationError) as caught:
            operation()
        assert caught.value.code == "ORCHESTRA_LAYOUT_MISSING"
        assert caught.value.repository == case.base
    with pytest.raises(layout.LayoutMigrationError, match="ORCHESTRA_LAYOUT_PARTIAL"):
        layout.require_project_layout(case.wt)
    assert snapshot(case.scope, case.wt) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("root,entry", [
    ("base", "workers"), ("base", "kb"), ("base", "layout.json"),
    ("base", ".layout-migration.json"), ("wt", ".layout-migration.json"),
    ("wt", "workers"), ("wt", "unknown"), ("wt", "archive"), ("wt", "pipelines"),
    ("wt", "layout.json"), ("scope", ".layout-migration.json"),
])
async def test_conflicting_state_blocks_resume(with_kb, root, entry):
    case = with_kb
    path = getattr(case, root) / ".orchestra" / entry
    if entry == "layout.json" and root == "base":
        path.write_text("invalid")
    elif entry == "workers":
        path.mkdir()
        (path / "lead.md").write_text("real memory")
    elif entry == ".layout-migration.json":
        path.write_text("{}")
    else:
        path.mkdir()
    db.save_session(case.row)
    before = snapshot(case.scope, case.wt)
    with pytest.raises(layout.LayoutMigrationError, match="ORCHESTRA_LAYOUT_MISSING"):
        await case.manager.ensure_loaded_by_id("target")
    assert not case.manager.sessions
    assert snapshot(case.scope, case.wt) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [
    "same-repo", "unrelated", "missing-scope", "invalid-marker", "missing-marker",
    "wrong-cwd", "subdirectory", "unregistered", "link-kb", "link-private",
    "link-workers", "link-marker", "legacy", "untracked-kb",
])
async def test_resume_requires_proven_boundaries(with_kb, scenario):
    case = with_kb
    marker = case.scope / layout.LAYOUT_FILE
    if scenario == "same-repo":
        case.row["scope"] = str(case.base)
    elif scenario == "unrelated":
        other = case.scope.parent / "other"
        other.mkdir()
        write_layout(other)
        case.row["scope"] = str(other)
    elif scenario == "missing-scope":
        case.row["scope"] = str(case.scope.parent / "gone")
    elif scenario == "invalid-marker":
        marker.write_text("{}")
    elif scenario == "missing-marker":
        marker.rename(case.scope / "saved")
    elif scenario == "wrong-cwd":
        case.row["cwd"] = str(case.base)
    elif scenario == "subdirectory":
        sub = case.wt / "sub"
        (sub / ".orchestra/kb").mkdir(parents=True)
        case.row["cwd"] = case.row["worktree_path"] = str(sub)
    elif scenario == "unregistered":
        case.wt = case.wt.rename(case.scope.parent / "moved")
        case.row["cwd"] = case.row["worktree_path"] = str(case.wt)
    elif scenario.startswith("link-"):
        path = marker if scenario == "link-marker" else (
            case.wt / ".orchestra" / scenario.removeprefix("link-")
        )
        saved = case.scope / "saved"
        if path.exists():
            path.rename(saved)
        path.symlink_to(saved)
    elif scenario == "legacy":
        (case.wt / "pipelines").mkdir()
    elif scenario == "untracked-kb":
        git(case.wt, "reset", "-q", "main", "--", ".orchestra/kb")
    db.save_session(case.row)
    with pytest.raises(layout.LayoutMigrationError, match="ORCHESTRA_LAYOUT_MISSING"):
        await case.manager.ensure_loaded_by_id("target")
    assert not case.manager.sessions


@pytest.mark.asyncio
async def test_deleted_worktree_still_unavailable(with_kb):
    case = with_kb
    db.save_session(case.row)
    case.wt.rename(case.scope.parent / "moved")
    with pytest.raises(TargetUnavailable, match="worktree_missing"):
        await case.manager.ensure_loaded_by_id("target")


@pytest.mark.asyncio
async def test_dirty_old_branch_still_requires_migration(nested):
    case = nested
    write_layout(case.base)
    # LEGACY_PATH_FIXTURE: an actual old branch triggers the migration probe.
    old = case.wt / "docs/workers"
    old.mkdir(parents=True)
    (old / "lead.md").write_text("pending edit")
    db.save_session(case.row)
    with pytest.raises(layout.LayoutMigrationError, match="ORCHESTRA_LAYOUT_DIRTY"):
        await case.manager.ensure_loaded_by_id("target")
    assert (old / "lead.md").read_text() == "pending edit"


@pytest.mark.asyncio
@pytest.mark.parametrize("overlay", [None, "\n\nOVERLAY"])
async def test_unkeyed_refresh_rechecks_memory_boundary(with_kb, provider, overlay):
    case = with_kb
    case.row["prompt_overlay"] = overlay
    db.save_session(case.row)
    session = await case.manager.ensure_loaded_by_id("target")
    workers = case.wt / ".orchestra/workers"
    workers.mkdir()
    (workers / "lead.md").write_text("pending memory")
    with pytest.raises(layout.LayoutMigrationError, match="ORCHESTRA_LAYOUT_MISSING"):
        await case.manager.send(
            session.id, "continue", provenance=MessageProvenance(origin="user", senders=("user",)),
        )
    provider.send.assert_not_awaited()
    await session._persist_task


@pytest.mark.asyncio
async def test_real_memory_appearing_after_load_wins(with_kb, provider):
    case = with_kb
    db.save_session(case.row)
    session = await case.manager.ensure_loaded_by_id("target")
    workers = case.wt / ".orchestra/workers"
    workers.mkdir()
    (workers / "lead.md").write_text("CURRENT PERSONAL")
    write_layout(case.wt, "workers", "kb")
    sent = await complete_job(case, provider)
    assert "CURRENT PERSONAL" in sent and "CURRENT PERSONAL" in session.system_prompt


@pytest.mark.asyncio
async def test_failed_keyed_delivery_retries_once_after_target_is_available(
    with_kb, provider, monkeypatch,
):
    from app import message_deliveries as deliveries

    case = with_kb
    db.save_session(case.row)
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda _target: None)
    delivery_id = "bf57aa23-5715-4cfb-8377-ac998d75cf0b"
    payload = dict(
        delivery_id=delivery_id, source_principal="operator:owner", source_scope=str(case.scope),
        target_session_id="target", target_name="lead", target_scope=str(case.scope),
        target_generation="session=target|task=|branch=topic|needs_switch=0",
        message="retry payload", rendered_message="retry payload",
        provenance=MessageProvenance(origin="user", senders=("user",)),
    )
    journal = case.wt / layout.JOURNAL_FILE
    journal.write_text("{}")
    await deliveries.accept_message_delivery(**payload)
    with pytest.raises(layout.LayoutMigrationError):
        await deliveries.run_message_delivery(delivery_id, manager=case.manager)
    assert deliveries._row(delivery_id)["state"] == "FAILED_BEFORE_SUBMIT"
    provider.send.assert_not_awaited()
    journal.rename(case.wt / "saved")
    for _ in range(2):
        await deliveries.accept_message_delivery(**payload)
        await deliveries.run_message_delivery(delivery_id, manager=case.manager)
    assert deliveries._row(delivery_id)["state"] == "SUBMITTED"
    provider.send.assert_awaited_once()
    assert provider.send.await_args.args[0].endswith("retry payload")
    session = case.manager.sessions["target"]
    await session._listen_task
    await session._persist_task
