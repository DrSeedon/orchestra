import json
import subprocess
from unittest.mock import AsyncMock

import pytest


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _repo(path):
    path.mkdir()
    _git(path, "init", "--template=", "-b", "main")
    _git(path, "config", "user.email", "worker@example.test")
    _git(path, "config", "user.name", "Test Worker")
    (path / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    _git(path, "add", ".gitignore")
    _git(path, "commit", "-m", "base")
    return path


@pytest.fixture
def nested_checkout(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    parent = _repo(tmp_path / "parent")
    (parent / "parent-only").write_text("parent commit\n", encoding="utf-8")
    _git(parent, "add", "parent-only")
    _git(parent, "commit", "-m", "parent change")
    info = parent / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "exclude").write_text("/worker/\n", encoding="utf-8")
    source = _repo(tmp_path / "source")
    worker = parent / "worker"
    _git(source, "worktree", "add", "-b", "worker", str(worker))
    return parent, worker


@pytest.fixture(params=["missing", "symlink"])
def partial_checkout(nested_checkout, request):
    parent, worker = nested_checkout
    marker = worker / ".git"
    marker.rename(worker / ".git.saved")
    if request.param == "symlink":
        marker.symlink_to(parent / ".git", target_is_directory=True)
    assert _git(worker, "rev-parse", "HEAD") == _git(parent, "rev-parse", "HEAD")
    return parent, worker


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    from app import db

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "state.sqlite")
    db.init_db()
    return db


def test_merge_and_review_probes_decline_a_partial_worker(partial_checkout, tmp_path):
    from app import merge_operations, merge_test_gate, work_review

    parent, worker = partial_checkout
    head = _git(parent, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="cannot resolve worker HEAD"):
        merge_operations._worker_head(str(worker))
    with pytest.raises(ValueError, match="cannot resolve merge target"):
        merge_operations._target_head(str(worker), "main")
    assert merge_test_gate.changed_paths(str(worker), target_sha=head) is None
    with pytest.raises(RuntimeError, match=r"\.git"):
        merge_test_gate._target_archive(str(worker), head, tmp_path)
    with pytest.raises(ValueError, match=r"\.git"):
        work_review.resolve_implementation_subject(str(worker), "main")


def test_probes_still_resolve_a_real_checkout(nested_checkout):
    from app import merge_operations, merge_test_gate, work_review

    parent, worker = nested_checkout
    for checkout in (parent, worker):
        head = _git(checkout, "rev-parse", "HEAD")
        assert merge_operations._worker_head(str(checkout)) == head
        assert merge_test_gate.changed_paths(str(checkout), target_ref="main") == []
        assert work_review.resolve_implementation_subject(str(checkout), "main") == {
            "target_sha": head, "worker_head": head,
        }


def test_worker_head_bounded_when_marker_disappears_after_validation(nested_checkout, monkeypatch):
    from app import merge_operations, workspace

    _, worker = nested_checkout
    original = workspace.bounded_git_env

    def remove_marker_after_validation(path):
        env = original(path)
        (worker / ".git").rename(worker / ".git.saved")
        return env

    monkeypatch.setattr(workspace, "bounded_git_env", remove_marker_after_validation)
    with pytest.raises(ValueError, match="cannot resolve worker HEAD"):
        merge_operations._worker_head(str(worker))


def test_advisory_diff_declines_the_parent_repo(partial_checkout, isolated_db, tmp_path):
    from app.work_review import summarize_review

    parent, worker = partial_checkout
    subject = {"session_id": "worker", "task_id": "1", "scope": str(parent)}
    isolated_db.task_run_receipt_open(worker_name="worker", **subject)
    receipt = isolated_db.review_receipt_reserve({
        **subject, "receipt_id": "review", "mode": "implementation",
        "subject_kind": "implementation", "artifact_path": str(tmp_path / "report.md"),
        "worker_head": _git(parent, "rev-parse", "HEAD^"),
        "worker_name": "worker", "runtime": "codex", "reviewer_model": "synthetic",
        "model_source": "direct", "task_source": "session_lookup", "job_id": "", "usage_event_id": "",
    })
    isolated_db.review_receipt_finish(receipt["receipt_id"], {"status": "completed"})
    summary = summarize_review(
        **subject, worktree=str(worker), worker_head=_git(parent, "rev-parse", "HEAD"),
    )
    assert summary["changed_after_review"] is None
    assert summary["comparison_error"]


def _session(parent, worker, *, with_worktree=True):
    from app.session import AgentSession

    return AgentSession(
        id="worker", name="worker", scope=str(parent), cwd=str(worker),
        worktree_path=str(worker) if with_worktree else None,
    )


@pytest.mark.asyncio
async def test_handoff_only_bounds_worker_paths(partial_checkout, isolated_db):
    parent, worker = partial_checkout
    session = _session(parent, worker)
    result = json.loads(await session._build_runtime_handoff(clean_handoff=True))
    assert [result[key] for key in ("branch", "status", "diff_stat")] == ["unavailable"] * 3

    nested = parent / "nested"
    nested.mkdir()
    session = _session(parent, nested, with_worktree=False)
    result = json.loads(await session._build_runtime_handoff(clean_handoff=True))
    assert result["branch"] == "main\n"
    assert result["status"] == ""


@pytest.fixture
def remove_worker(monkeypatch):
    from app.deps import manager

    remove = AsyncMock()
    monkeypatch.setattr(manager, "remove", remove)
    return remove


async def _archive(session, head):
    from app.merge_operations import _auto_archive_after_merge

    return await _auto_archive_after_merge(
        {"session_id": session.id, "worker_name": session.name, "scope": session.scope},
        {"git": {"worker_head": head}},
    )


@pytest.mark.asyncio
async def test_auto_archive_holds_a_partial_worker(partial_checkout, isolated_db, remove_worker):
    parent, worker = partial_checkout
    session = _session(parent, worker)
    isolated_db.save_session(session._to_db_dict())
    outcome = await _archive(session, _git(parent, "rev-parse", "HEAD"))
    assert outcome["status"] == "FAILED"
    assert ".git" in outcome["error"]
    remove_worker.assert_not_awaited()


@pytest.mark.parametrize("ignored", [False, True])
@pytest.mark.asyncio
async def test_archive_and_handoff_handle_unreadable_dirs(
    nested_checkout, isolated_db, remove_worker, ignored,
):
    parent, worker = nested_checkout
    locked = worker / ("__pycache__" if ignored else "locked")
    nested = locked / "nested"
    nested.mkdir(parents=True)
    (nested / "unique").write_text("uncommitted work\n", encoding="utf-8")
    locked.chmod(0o644)
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=worker, check=True, capture_output=True, text=True,
        )
        if not ignored and not status.stderr:
            pytest.skip("this test requires an unreadable directory to produce a Git warning")
        assert not status.stdout
        session = _session(parent, worker)
        isolated_db.save_session(session._to_db_dict())
        outcome = await _archive(session, _git(worker, "rev-parse", "HEAD"))
        result = json.loads(await session._build_runtime_handoff(clean_handoff=True))
        if ignored:
            assert outcome == {"status": "ARCHIVED"}
            assert result["status"] == ""
            remove_worker.assert_awaited_once_with(session.id, force=False)
        else:
            assert outcome["status"] == "FAILED"
            assert "git status failed" in outcome["error"]
            assert result["status"] == "unavailable"
            remove_worker.assert_not_awaited()
    finally:
        locked.chmod(0o755)
