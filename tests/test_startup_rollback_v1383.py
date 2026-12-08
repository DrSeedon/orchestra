"""Exercise the independent guard against a disposable Git repo, never live systemd."""
import http.server
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from scripts import startup_rollback as guard


def git(repo, *args):
    return guard.git(repo, *args)


@pytest.fixture
def deployment(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.test")
    source = repo / "candidate.py"
    source.write_text("value = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "good")
    good = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "last-known-good")
    source.write_text("def broken(\n")
    git(repo, "commit", "-am", "bad")
    bad = git(repo, "rev-parse", "HEAD")
    marker = tmp_path / "attempt.json"
    # Stable installation survives a broken import and rollback of repository files.
    script = tmp_path / "installed-guard.py"
    shutil.copyfile(guard.__file__, script)
    return repo, good, bad, marker, script


def hook(deployment, action, *, invocation="startup-A", result="", extra=(), check=True):
    repo, _, _, marker, script = deployment
    return subprocess.run(
        [sys.executable, str(script), action, "--repo", str(repo), "--marker", str(marker), *extra],
        env={**os.environ, "INVOCATION_ID": invocation, "SERVICE_RESULT": result},
        check=check, capture_output=True, text=True, timeout=15,
    )


def test_import_failure_restores_exact_tree_without_rewriting_history(deployment):
    repo, good, bad, _, _ = deployment
    # A legacy branch may share the tag name; the guard must pin the tag.
    git(repo, "branch", "last-known-good", bad)
    hook(deployment, "arm")
    broken = subprocess.run(
        [sys.executable, "-c", "import candidate"], cwd=repo, capture_output=True,
    )
    assert broken.returncode != 0
    assert b"SyntaxError" in broken.stderr
    hook(deployment, "failed", result="exit-code")
    assert git(repo, "rev-parse", "HEAD^{tree}") == git(repo, "rev-parse", f"{good}^{{tree}}")
    assert git(repo, "rev-parse", "HEAD^") == bad
    assert git(repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert git(repo, "rev-parse", guard.TAG) == good
    subprocess.run([sys.executable, "-c", "import candidate; assert candidate.value == 1"], cwd=repo, check=True)
    fallback = git(repo, "rev-parse", "HEAD")
    hook(deployment, "arm", invocation="startup-B")
    hook(deployment, "failed", invocation="startup-B", result="timeout")
    assert git(repo, "rev-parse", "HEAD") == fallback, "no repeated rollback on known-good tree"


@pytest.mark.parametrize("failure", ["timeout", "signal", "oom-kill"])
def test_startup_failure_without_ready_rolls_back(deployment, failure):
    repo, good, _, _, _ = deployment
    hook(deployment, "arm")
    hook(deployment, "failed", result=failure)
    assert git(repo, "rev-parse", "HEAD^{tree}") == git(repo, "rev-parse", f"{good}^{{tree}}")


def test_http_timeout_after_notify_never_promotes_candidate(deployment):
    repo, good, bad, _, _ = deployment
    hook(deployment, "arm")
    # Emulate a legacy app updating the tag before a failed HTTP check.
    git(repo, "tag", "-f", "last-known-good", bad)
    with http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler) as server:
        # Bound but not serving: no external network and deterministic timeout.
        url = f"http://127.0.0.1:{server.server_port}/static/css/style.css"
        post = hook(deployment, "ready", extra=("--health-url", url, "--health-timeout", "0.1"), check=False)
    assert post.returncode == 1
    assert "timed out" in post.stderr
    hook(deployment, "failed", result="exit-code")
    assert git(repo, "rev-parse", guard.TAG) == good
    assert git(repo, "rev-parse", "HEAD^{tree}") == git(repo, "rev-parse", f"{good}^{{tree}}")


def test_successful_readiness_promotes_and_later_crash_does_not_rollback(deployment):
    repo, _, _, _, _ = deployment
    (repo / "candidate.py").write_text("value = 2\n")
    git(repo, "commit", "-am", "fixed candidate")
    head = git(repo, "rev-parse", "HEAD")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            hook(deployment, "arm")
            hook(deployment, "ready", extra=("--health-url", f"http://127.0.0.1:{server.server_port}/"))
        finally:
            server.shutdown()
            thread.join()
    assert git(repo, "rev-parse", guard.TAG) == head
    hook(deployment, "failed", result="signal")
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("reason", ["success", "stale", "dirty", "changed-head", "changed-tag", "missing-tag"])
def test_guard_refuses_unsafe_or_unrelated_rollback(deployment, reason):
    repo, _, bad, _, _ = deployment
    if reason == "missing-tag":
        git(repo, "tag", "-d", "last-known-good")
    hook(deployment, "arm")
    if reason == "dirty":
        (repo / "candidate.py").write_text("unsaved local change\n")
    elif reason == "changed-head":
        git(repo, "commit", "--allow-empty", "-m", "concurrent change")
    elif reason == "changed-tag":
        git(repo, "tag", "-f", "last-known-good", bad)
        # The candidate itself is an allowed legacy tag target; use a distinct commit.
        tag_target = git(repo, "commit-tree", "HEAD^{tree}", "-m", "unrelated tag")
        git(repo, "tag", "-f", "last-known-good", tag_target)
    before = git(repo, "rev-parse", "HEAD")
    result = hook(
        deployment, "failed", invocation="startup-B" if reason == "stale" else "startup-A",
        result="success" if reason == "success" else "timeout", check=False,
    )
    assert result.returncode == (0 if reason in ("success", "stale") else 1)
    assert git(repo, "rev-parse", "HEAD") == before
    if reason == "dirty":
        assert "unsaved local change" in (repo / "candidate.py").read_text()


def test_guard_dropin_syntax(tmp_path):
    if not shutil.which("systemd-analyze"):
        pytest.skip("systemd-analyze is unavailable")
    root = Path(__file__).resolve().parents[1]
    conf = (root / "deploy/orchestra-startup-rollback.conf").read_text()
    unit = tmp_path / "guard-test.service"
    unit.write_text(
        "[Unit]\nDescription=isolated syntax check\n[Service]\nExecStart=/bin/true\n"
        + conf.replace("/usr/local/libexec/orchestra-startup-rollback.py", str(root / "scripts/startup_rollback.py"))
    )
    result = subprocess.run(["systemd-analyze", "verify", str(unit)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_rollback_refuses_to_overwrite_ignored_runtime_file(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.test")
    tracked = repo / "runtime.txt"
    tracked.write_text("old tracked content")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "good")
    good = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "last-known-good")
    git(repo, "rm", "runtime.txt")
    (repo / ".gitignore").write_text("/runtime.txt\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-m", "candidate uses runtime file")
    head = git(repo, "rev-parse", "HEAD")
    tracked.write_text("live untracked runtime content")
    marker = tmp_path / "attempt.json"
    guard.arm(repo, marker, "attempt")
    with pytest.raises(subprocess.CalledProcessError):
        guard.failed(repo, marker, "attempt", "exit-code")
    assert tracked.read_text() == "live untracked runtime content"
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "rev-parse", guard.TAG) == good
