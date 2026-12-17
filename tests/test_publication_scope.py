"""Publication policy across isolated Git repositories sharing one scanner."""
import gzip
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from app import forbidden_strings as guard, publication_secrets, workspace
from scripts.install_git_hooks import install_hooks


ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ("scopealias", "overlayalias", "derivedalias", "profilealias")
SHAPE = "y0_" + "Z" * 40


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")


def repository(path):
    write(path / ".gitignore", ".env\ndata/\nworktrees/\n__pycache__/")
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Fixture")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "add", ".gitignore")
    git(path, "commit", "-qm", "base")
    return path


def linked(repo, path):
    git(repo, "worktree", "add", "-qb", "topic", str(path))
    return path


@pytest.fixture
def core(tmp_path, monkeypatch):
    for key in (guard.ENV_VAR, guard.PUBLIC_ENV_VAR, "ORCHESTRA_PROVIDER_ACCOUNTS_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    overlay = tmp_path / "overlay"
    write(overlay / guard.OVERLAY_PUBLIC_REL_PATH, "ci:overlayalias")
    write(overlay / "projects.yaml", "projects:\n  - tag: derivedalias")
    write(overlay / "provider_accounts.json", '{"profiles": {"profilealias": {}}}')
    monkeypatch.setenv(guard.OVERLAY_ENV_VAR, str(overlay))

    repo = repository(tmp_path / "core")
    monkeypatch.setattr(publication_secrets, "PLATFORM_ROOT", repo)
    write(repo / guard.REL_PATH, "ci:protectedentry")
    write(repo / ".env", "FIXTURE_TOKEN=synthetic-platform-value")
    # Minimal canonical hook installation. No runtime, overlay loader or venv.
    for name in ("app/__init__.py", "app/forbidden_strings.py",
                 "app/publication_secrets.py", "scripts/secret_scan.py"):
        (repo / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / name, repo / name)
    git(repo, "add", "app", "scripts")
    git(repo, "commit", "-qm", "scanner")
    return repo


def target(core, kind):
    if kind == "core":
        return core  # no local public list
    write(core / guard.PUBLIC_REL_PATH, "scopealias")
    repo = repository(core / "worktrees" / "other")
    if kind == "marked":
        write(repo / guard.PUBLIC_REL_PATH, "ownalias")
    return repo


def merge(repo, worker):
    return workspace.merge_worktree_to_main(str(worker), str(repo), target_branch="main")


@pytest.mark.parametrize("with_hooks", [False, True])
def test_private_merge_scopes_both_squash_and_installed_hook(core, monkeypatch, with_hooks):
    repo = target(core, "private")
    worker = linked(repo, core / "worktrees" / "worker")
    if with_hooks:
        install_hooks(repo, core)
    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(core / guard.PUBLIC_REL_PATH))
    text = " ".join(PUBLIC)
    write(worker / "note", text)
    git(worker, "add", "note")
    git(worker, "commit", "-qm", text)
    if with_hooks:
        remote = core.parent / "remote.git"
        git(worker, "init", "-q", "--bare", str(remote))
        git(worker, "push", "--dry-run", str(remote), "HEAD:refs/heads/topic")
        assert git(remote, "branch") == ""
    result = merge(repo, worker)
    assert result["ok"], result
    assert git(repo, "show", "HEAD:note") == text
    assert git(repo, "log", "-1", "--format=%s") == text


@pytest.mark.parametrize("kind,term", [
    ("core", "derivedalias"), ("core", "overlayalias"),
    ("marked", "ownalias"), ("marked", "profilealias"),
])
@pytest.mark.parametrize("source", ["message", "tree"])
def test_public_squash_refused_before_ref_update(core, tmp_path, kind, term, source):
    repo = target(core, kind)
    worker = linked(repo, tmp_path / "outside")
    base = git(repo, "rev-parse", "main")
    write(worker / "note", term if source == "tree" else "clean")
    git(worker, "add", "note")
    git(worker, "commit", "-qm", term if source == "message" else "update")
    result = merge(repo, worker)
    assert not result["ok"] and result["code"] == "FORBIDDEN_STRING"
    assert term not in result["error"]
    assert git(repo, "rev-parse", "main") == base


@pytest.mark.parametrize("source,value", [
    ("path", "ProtectedEntry"), ("archive", "synthetic-platform-value"),
    ("message", "synthetic-worker-value"), ("tree", "synthetic-target-value"),
    ("regex", SHAPE),
])
def test_private_merge_keeps_secrets(core, tmp_path, source, value):
    repo = target(core, "private")
    worker = linked(repo, tmp_path / "outside")
    base = git(repo, "rev-parse", "main")
    write(repo / ".env", "FIXTURE_TOKEN=synthetic-target-value")
    write(worker / ".env", "FIXTURE_TOKEN=synthetic-worker-value")
    path = worker / (value if source == "path" else "note")
    if source == "archive":
        path.write_bytes(gzip.compress(value.encode()))
    else:
        write(path, value if source in ("tree", "regex") else "clean")
    git(worker, "add", path.name)
    git(worker, "commit", "-qm", value if source == "message" else "update")
    install_hooks(repo, core)
    result = merge(repo, worker)
    assert not result["ok"] and value not in result["error"]
    if source == "regex":
        assert "squash commit failed" in result["error"] and "note:1:" in result["error"]
    else:
        assert result["code"] == "FORBIDDEN_STRING"
    assert git(repo, "rev-parse", "main") == base


@pytest.mark.parametrize("kind", ["core", "marked", "private"])
@pytest.mark.parametrize("use_link", [False, True])
def test_canonical_scanner_and_git_hooks(core, tmp_path, kind, use_link):
    repo = target(core, kind)
    cwd = linked(repo, tmp_path / "outside") if use_link else repo
    term = {"core": "derivedalias", "marked": "ownalias", "private": " ".join(PUBLIC)}[kind]
    write(cwd / "note", term)
    git(cwd, "add", "note")
    write(cwd / "message", term)
    head = git(cwd, "commit-tree", git(cwd, "write-tree"), "-p", "HEAD", "-m", term)
    feed = f"refs/heads/topic {head} refs/heads/topic {git(cwd, 'rev-parse', 'HEAD')}\n"
    install_hooks(repo, core)
    scanner = [sys.executable, "-I", "-S", str(core / "scripts/secret_scan.py")]
    for command in (
        [*scanner, "--all-files"], [*scanner, "--staged"],
        [*scanner, "--commit-msg", "message"], [*scanner, "--pre-push"],
        ["git", "hook", "run", "pre-commit"],
        ["git", "hook", "run", "commit-msg", "--", "message"],
        [str(repo / ".git/hooks/pre-push")],
    ):
        result = subprocess.run(command, input=feed, cwd=cwd, capture_output=True, text=True)
        assert result.returncode == (0 if kind == "private" else 1), result.stderr
        assert term not in result.stderr


def test_foreign_hook_git_environment_cannot_redirect_platform_lookup(core, tmp_path, monkeypatch):
    repo = target(core, "private")
    worker = linked(repo, core / "worktrees" / "worker")
    scanner_checkout = linked(core, tmp_path / "scanner")
    install_hooks(repo, scanner_checkout)
    write(worker / "note", "overlayalias")
    git(worker, "add", "note")
    monkeypatch.setenv("GIT_DIR", git(worker, "rev-parse", "--absolute-git-dir"))
    monkeypatch.setenv("GIT_WORK_TREE", str(worker))
    monkeypatch.setenv("GIT_COMMON_DIR", str(repo / ".git"))
    git(worker, "hook", "run", "pre-commit")


def test_private_scope_skips_overlay_fallback_but_public_scan_requires_it(core, tmp_path, monkeypatch):
    repo = target(core, "private")
    (core / guard.REL_PATH).unlink()
    write(repo / "note", "overlayalias")
    git(repo, "add", "note")
    scan = [sys.executable, core / "scripts/secret_scan.py", "--staged"]
    assert subprocess.run(scan, cwd=repo, capture_output=True).returncode == 0
    assert subprocess.run([*scan, "--public"], cwd=repo, capture_output=True).returncode == 1
    monkeypatch.setenv(guard.OVERLAY_ENV_VAR, str(tmp_path / "missing"))
    assert subprocess.run(scan, cwd=repo, capture_output=True).returncode == 0
    assert subprocess.run([*scan, "--public"], cwd=repo, capture_output=True).returncode == 2


def test_public_identity_and_rule_failures_are_closed(core, tmp_path, monkeypatch):
    repo = target(core, "marked")
    scan = [sys.executable, core / "scripts/secret_scan.py", "--staged"]
    with pytest.raises(RuntimeError):
        guard.is_public_repository(tmp_path / "missing-repo")
    marker = repo / guard.PUBLIC_REL_PATH
    marker.unlink()
    marker.symlink_to(tmp_path / "missing")
    assert subprocess.run(scan, cwd=repo, capture_output=True).returncode == 2
    monkeypatch.setenv(guard.PUBLIC_ENV_VAR, str(tmp_path / "missing"))
    assert subprocess.run(scan, cwd=core, capture_output=True).returncode == 2


def test_broken_scanner_checkout_cannot_downgrade_public_scope(core, tmp_path):
    repo = target(core, "private")
    checkout = linked(core, tmp_path / "scanner")
    write(checkout / ".git", "gitdir: missing")
    scan = [sys.executable, checkout / "scripts/secret_scan.py", "--staged"]
    assert subprocess.run(scan, cwd=repo, capture_output=True).returncode == 2


def test_standalone_scanner_does_not_inherit_enclosing_repository(core):
    repo = target(core, "private")
    bundle = repo / "worktrees" / "bundle"
    for folder in ("app", "scripts"):
        shutil.copytree(core / folder, bundle / folder)
    write(bundle / guard.PUBLIC_REL_PATH, "scopealias")
    write(repo / "note", "scopealias")
    git(repo, "add", "note")
    scan = [sys.executable, bundle / "scripts/secret_scan.py", "--staged"]
    assert subprocess.run(scan, cwd=repo, capture_output=True).returncode == 0
