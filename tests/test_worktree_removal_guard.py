"""Git inspection and removal must refer to the exact worker directory."""

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from app import private_folder, workspace as ws, worktree_cleanup, worktree_dirs


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def init(repo):
    repo.mkdir()
    git(repo, "init", "--template=", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text("worktrees/\n__pycache__/\n")
    (repo / "src").mkdir()
    (repo / "src" / "file").write_text("source")
    git(repo, "add", ".")
    git(repo, "commit", "-m", repo.name)
    return repo


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = init(tmp_path / "source")
    monkeypatch.setattr(ws, "WORKTREE_ROOT", root / "worktrees")
    return root


def managed(repo):
    return ws.WORKTREE_ROOT / ws._slugify(str(repo)) / "worker"


def force_remove(repo, wt):
    ws.remove_worktree(str(repo), str(wt), force=True, worker_name="worker")


def test_missing_marker_never_reads_enclosing_checkout(repo):
    wt = managed(repo)
    wt.mkdir(parents=True)
    (wt / ".orchestra").mkdir()
    private = repo / private_folder.PRIVATE_REL
    private.mkdir(parents=True)
    (wt / private_folder.PRIVATE_REL).symlink_to(private)
    raw = f"?? {private_folder.PRIVATE_REL}\n"
    assert private_folder.filter_worktree_status(wt, raw) == raw
    assert ws.repo_root(str(wt)) == str(repo)  # intentional scope discovery
    assert ws._worktree_status(wt).returncode
    with pytest.raises(ValueError, match=r"\.git"):
        ws.resolve_base_branch(str(wt))
    with pytest.raises(RuntimeError, match=r"\.git"):
        ws.inspect_worktree_identity(str(wt))
    with ws.wip_git_budget():
        snapshot = ws.branch_wip_status(str(wt), "main")
        ready = ws.wip_readiness(str(wt), "main", "idle", snapshot)
    assert ".git" in snapshot["error"]
    assert ready["worker_head"] is ready["target_head"] is None
    assert "RECHECK_WIP" in ready["recovery_codes"]
    assert ".git" in ws.branch_content_status(str(wt), "main")["error"]
    result = worktree_cleanup.clean_worktree(str(wt), main_checkout=str(repo), target_ref="main")
    assert result["state"] == "refused" and ".git" in result["reason"]


def test_marker_disappears_between_check_and_git(repo):
    wt = managed(repo)
    git(repo, "worktree", "add", "-b", "worker", str(wt))
    env = ws.bounded_git_env(wt)
    (wt / ".git").unlink()
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, env=env, capture_output=True)
    assert result.returncode and not result.stdout
    with pytest.raises(ws.WorktreeRemovalError, match="registered"):
        force_remove(repo, wt)
    assert (wt / "src/file").read_text() == "source"


def test_inherited_git_overrides_and_legacy_cross_repo_scope(repo, tmp_path, monkeypatch):
    other = init(tmp_path / "scope")
    wt = tmp_path / "outside managed root"
    git(repo, "worktree", "add", "-b", "worker", str(wt))
    git(wt, "commit", "--allow-empty", "-m", "worker change")
    head = git(wt, "rev-parse", "HEAD")
    (wt / "local").touch()
    for key, value in {
        "GIT_DIR": other / ".git", "GIT_COMMON_DIR": other / ".git",
        "GIT_WORK_TREE": other, "GIT_INDEX_FILE": other / ".git/index",
        "GIT_OBJECT_DIRECTORY": other / ".git/objects", "GIT_CEILING_DIRECTORIES": "/",
        "GIT_CONFIG_COUNT": 1, "GIT_CONFIG_KEY_0": "core.worktree", "GIT_CONFIG_VALUE_0": other,
    }.items():
        monkeypatch.setenv(key, str(value))
    snapshot = ws.branch_wip_status(str(wt))
    assert snapshot["uncommitted"] == ["local"]
    assert snapshot["unmerged_commits"] == ["worker change"]
    assert ws.wip_readiness(str(wt), "main", "idle", snapshot)["worker_head"] == head
    assert ws.branch_content_status(str(wt), "main")["commits_ahead"] == 1
    with pytest.raises(ws.WorktreeRemovalError):
        force_remove(other, wt)
    ws.remove_worktree(str(other), str(wt))
    assert not wt.exists() and (other / "src/file").is_file()


def test_incomplete_porcelain_never_reports_clean(repo, monkeypatch):
    original = ws._git_cmd

    def warn(args, **kw):
        result = original(args, **kw)
        if "status" in args:
            assert not result.returncode and not result.stdout
            result.stderr = "warning: skipped a directory"
        return result

    monkeypatch.setattr(ws, "_git_cmd", warn)
    assert "skipped" in ws.branch_wip_status(str(repo))["error"]


@pytest.mark.parametrize("kind", ["primary", "symlink", "copied", "swapped", "locked", "alias"])
def test_unproven_checkout_is_untouched(repo, tmp_path, kind):
    wt = managed(repo)
    valid = tmp_path / "linked"
    git(repo, "worktree", "add", "-b", "linked", str(valid))
    if kind == "primary":
        wt = repo
    elif kind == "alias":
        wt.parent.mkdir(parents=True)
        wt.symlink_to(valid)
    elif kind == "locked":
        wt = valid
        git(repo, "worktree", "lock", str(wt))
    elif kind == "swapped":
        git(repo, "worktree", "add", "-b", "worker", str(wt))
        (wt / ".git").write_bytes((valid / ".git").read_bytes())
    else:
        wt.mkdir(parents=True)
        if kind == "symlink":
            (wt / ".git").symlink_to(repo / ".git")
        else:
            (wt / ".git").write_bytes((valid / ".git").read_bytes())
    blocked = wt / "blocked"
    blocked.mkdir()
    blocked.chmod(0o644)
    try:
        with pytest.raises(ws.WorktreeRemovalError):
            force_remove(repo, wt)
        assert blocked.stat().st_mode & 0o777 == 0o644
        assert (valid / ".git").is_file()
    finally:
        blocked.chmod(0o755)


@pytest.mark.parametrize("operation", ["remove", "discard", "residue"])
def test_normalizes_owned_directories_only(repo, tmp_path, operation):
    wt = managed(repo)
    if operation == "residue":
        git(repo, "branch", "worker")
        wt.mkdir(parents=True)
    else:
        prepared = ws.create_worktree(str(repo), "worker", include_dotenv=False)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    (wt / "link").symlink_to(outside)
    blocked = wt / "__pycache__"
    blocked.mkdir()
    (blocked / "nested").mkdir()
    (blocked / "nested" / "file").touch()
    outside.chmod(0o644)
    blocked.chmod(0o644)
    try:
        if operation == "remove":
            assert ws._worktree_status(wt).returncode == 0
            ws.remove_worktree(str(repo), str(wt))
        elif operation == "discard":
            ws.discard_prepared_worktree(str(repo), prepared)
        else:
            ws.remove_worktree(str(repo), str(wt), force=True,
                               worker_name="worker", expected_branch="worker")
        assert not wt.exists()
        assert outside.stat().st_mode & 0o777 == 0o644
        force_remove(repo, wt)
    finally:
        outside.chmod(0o755)
    assert (outside / "keep").exists()


@pytest.mark.parametrize("kind", ["no_force", "no_name", "wrong_name", "outside", "wrong_repo",
                                  "alias", "nested", "bare", "broken_marker", "registry_error"])
def test_ambiguous_residue_is_preserved(repo, tmp_path, kind):
    wt = managed(repo)
    git(repo, "branch", "worker")
    if kind == "outside":
        wt = tmp_path / "worker"
    elif kind == "alias":
        ws.WORKTREE_ROOT.symlink_to(tmp_path)
    wt.mkdir(parents=True)
    payload = wt / "keep"
    payload.write_text("unique")
    if kind == "nested":
        init(wt / "child")
    elif kind == "bare":
        git(wt, "init", "--bare", "child")
    elif kind == "broken_marker":
        (wt / ".git").symlink_to("missing")
    elif kind == "wrong_repo":
        repo = init(tmp_path / "other")
    elif kind == "registry_error":
        (repo / ".git/HEAD").rename(repo / ".git/HEAD.saved")
    name = {"no_name": "", "wrong_name": "other"}.get(kind, "worker")
    reason = "nested Git repository" if kind in {"nested", "bare"} else None
    with pytest.raises(ws.WorktreeRemovalError, match=reason):
        ws.remove_worktree(str(repo), str(wt), force=kind != "no_force",
                           worker_name=name, expected_branch="worker")
    assert payload.read_text() == "unique"


def test_colliding_repo_slugs_do_not_authorize_residue_removal(repo):
    source = init(repo.parent / ("r" * 85 + "source"))
    other = init(repo.parent / ("r" * 85 + "other"))
    wt = managed(source)
    assert wt == managed(other)
    git(source, "branch", "worker")
    wt.mkdir(parents=True)
    payload = wt / "keep"
    payload.write_text("unique")
    sibling = wt.parent / "sibling"
    git(source, "worktree", "add", "-b", "sibling", str(sibling))

    for candidate in (other, source):
        with pytest.raises(ws.WorktreeRemovalError, match="branch"):
            force_remove(candidate, wt)
        assert payload.read_text() == "unique"
    with pytest.raises(ws.WorktreeRemovalError, match="branch"):
        ws.remove_worktree(str(other), str(wt), force=True,
                           worker_name="worker", expected_branch="worker")
    assert payload.read_text() == "unique"
    assert (sibling / "src/file").read_text() == "source"
    ws.remove_worktree(str(source), str(sibling), force=True, worker_name="sibling")
    assert not sibling.exists() and payload.read_text() == "unique"


def test_permission_repair_failure_preserves_created_branch(repo, monkeypatch):
    prepared = ws.create_worktree(str(repo), "worker", include_dotenv=False)

    def fail(_path):
        raise PermissionError("repair failed")

    monkeypatch.setattr(worktree_dirs, "ensure_owner_tree", fail)
    with pytest.raises(RuntimeError, match="repair failed"):
        ws.discard_prepared_worktree(str(repo), prepared)
    assert git(repo, "rev-parse", prepared.branch) == prepared.initial_head
    assert (Path(prepared.path) / ".git").is_file()


@pytest.mark.parametrize("replace", [False, True])
def test_concurrent_removal_or_replacement(repo, tmp_path, monkeypatch, replace):
    wt = managed(repo)
    git(repo, "worktree", "add", "-b", "worker", str(wt))
    lock = ws.repo_mutation_lock

    @contextmanager
    def raced(path):
        with lock(path):
            wt.rename(tmp_path / "retained")
            git(repo, "worktree", "prune", "--expire=now")
            if replace:
                wt.mkdir()
                (wt / "keep").touch()
            yield

    monkeypatch.setattr(ws, "repo_mutation_lock", raced)
    if replace:
        with pytest.raises(ws.WorktreeRemovalError):
            force_remove(repo, wt)
        assert (wt / "keep").exists()
    else:
        force_remove(repo, wt)
        assert not wt.exists()


def test_create_without_template_under_restrictive_umask(repo):
    # Exercise a real inherited mask in an isolated child, including creation
    # of the Git info directory when the template did not provide one.
    script = """
import sys
from pathlib import Path
from app import workspace
workspace.WORKTREE_ROOT = Path(sys.argv[1]) / "worktrees"
prepared = workspace.create_worktree(sys.argv[1], "worker", include_dotenv=False)
assert (Path(prepared.path) / "src/file").read_text() == "source"
workspace.discard_prepared_worktree(sys.argv[1], prepared)
"""
    subprocess.run([sys.executable, "-c", script, str(repo)], check=True, umask=0o133)
    assert (repo / ".git/info/exclude").is_file()
    assert not managed(repo).exists()


def test_symlink_to_enclosing_checkout_has_no_worker_identity(repo):
    wt = managed(repo)
    wt.parent.mkdir(parents=True)
    wt.symlink_to(repo)
    with pytest.raises(ws.WorktreeRemovalError):
        ws.bounded_git_env(wt)
    with pytest.raises(RuntimeError):
        ws.inspect_worktree_identity(str(wt))
    snapshot = ws.branch_wip_status(str(wt))
    assert "error" in snapshot
    assert ws.wip_readiness(str(wt), "main", "idle", snapshot)["worker_head"] is None
    assert "error" in ws.branch_content_status(str(wt), "main")


@pytest.mark.parametrize("kind", ["retained", "missing", "reused", "switched"])
def test_worker_branch_checked_under_lock(repo, tmp_path, kind):
    wt = managed(repo)
    if kind == "switched":
        git(repo, "worktree", "add", "-b", "other", str(wt))
    else:
        wt.mkdir(parents=True)
    if kind != "missing":
        git(repo, "branch", "worker")
    if kind == "reused":
        git(repo, "worktree", "add", str(tmp_path / "other"), "worker")
    (wt / "keep").touch()

    def remove():
        ws.remove_worktree(str(repo), str(wt), force=True,
                           worker_name="worker", expected_branch="worker")

    if kind == "retained":
        remove()
        assert not wt.exists()
        assert git(repo, "rev-parse", "worker") == git(repo, "rev-parse", "main")
    else:
        with pytest.raises(ws.WorktreeRemovalError, match="branch"):
            remove()
        assert (wt / "keep").exists()


def test_absent_directory_with_live_registration_is_ambiguous(repo, tmp_path):
    wt = managed(repo)
    git(repo, "worktree", "add", "-b", "worker", str(wt))
    wt.rename(tmp_path / "retained")
    with pytest.raises(ws.WorktreeRemovalError, match="registered"):
        force_remove(repo, wt)
