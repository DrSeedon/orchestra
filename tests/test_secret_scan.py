"""Exercise the actual scanner process against isolated Git indexes and commits."""

import gzip
from pathlib import Path
import subprocess
import sys

import pytest

from app import forbidden_strings

SCANNER = Path(__file__).resolve().parents[1] / "scripts" / "secret_scan.py"
TERMS = ["acmeorg", "AcmeOrg", "ACMEORG", "y0_" + "Z" * 40]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    stop = tmp_path / "forbidden-strings.txt"
    stop.write_text("ci:acmeorg\nExactID\n")
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(stop))
    folder = tmp_path / "repo"
    folder.mkdir()
    monkeypatch.chdir(folder)
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-qm", "base")
    return folder


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def scan(*args, term=None, stdin=""):
    result = subprocess.run([sys.executable, SCANNER, *args], input=stdin, capture_output=True, text=True)
    assert result.returncode == (1 if term else 0), result.stderr
    if term:
        assert term.lower() not in (result.stdout + result.stderr).lower()
        assert ("yandex-oauth" if term.startswith("y0_") else "forbidden-string") in result.stderr


@pytest.mark.parametrize("term", TERMS)
@pytest.mark.parametrize("source", ["path", "contents", "archive", "message"])
def test_hooks_and_all_files_reject_each_source(repo, source, term):
    base = git("rev-parse", "HEAD")
    message = "update"
    if source == "message":
        message = term
        (repo / "message").write_text(message)
        scan("--commit-msg", "message", term=term)
    else:
        path = repo / (term if source == "path" else "file")
        payload = term.encode() if source == "contents" else b""
        if source == "archive":
            payload = gzip.compress(term.encode())
        path.write_bytes(payload)
        git("add", path.name)
        scan("--staged", term=term)
        scan("--all-files", term=term)
    git("commit", "--allow-empty", "-qm", message)
    head = git("rev-parse", "HEAD")
    scan("--pre-push", term=term, stdin=f"refs/heads/topic {head} refs/heads/topic {base}\n")


def test_staged_reads_index_all_files_includes_unstaged_changes(repo):
    path = repo / "safe"
    path.write_text("exactid")
    git("add", path.name)
    (repo / "AcmeOrg").write_text("ACMEORG")  # untracked
    scan("--all-files")
    path.write_text("AcmeOrg")
    scan("--staged")
    scan("--all-files", term="acmeorg")
    git("add", path.name)
    path.write_text("clean")
    scan("--staged", term="acmeorg")
    scan("--all-files", term="acmeorg")


def test_diagnostics_redact_mixed_matches_and_archive_paths(repo):
    name = "AcmeOrg." + TERMS[-1]
    (repo / name).write_bytes(gzip.compress(b"ACMEORG"))
    git("add", name)
    result = subprocess.run([sys.executable, SCANNER, "--staged"], capture_output=True, text=True)
    assert result.returncode == 1
    assert "forbidden-string" in result.stderr and "yandex-oauth" in result.stderr
    assert "acmeorg" not in result.stderr.lower() and TERMS[-1] not in result.stderr


def test_secrets_only_skips_layer2_while_enforcing_layer1_and_regexes(tmp_path, monkeypatch):
    l1 = tmp_path / "l1.txt"
    l1.write_text("ci:real-secret-entry\n", encoding="utf-8")
    l2 = tmp_path / "l2.txt"
    l2.write_text("ci:studio-demo\n", encoding="utf-8")
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(l1))
    monkeypatch.setenv(forbidden_strings.PUBLIC_ENV_VAR, str(l2))
    monkeypatch.delenv(forbidden_strings.OVERLAY_ENV_VAR, raising=False)

    folder = tmp_path / "repo"
    folder.mkdir()
    monkeypatch.chdir(folder)
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")

    # Layer 2 project name blocks default modes, passes --secrets-only.
    (folder / "studio-demo").mkdir()
    (folder / "studio-demo" / "task.txt").write_text("project studio-demo\n", encoding="utf-8")
    git("add", "studio-demo/task.txt")
    (folder / "msg.txt").write_text("task for studio-demo\n", encoding="utf-8")

    for mode in (["--staged"], ["--all-files"], ["--commit-msg", "msg.txt"]):
        blocked = subprocess.run([sys.executable, SCANNER, *mode], capture_output=True, text=True)
        assert blocked.returncode == 1, blocked.stderr
        assert "studio-demo" not in blocked.stderr.lower()
        allowed = subprocess.run(
            [sys.executable, SCANNER, "--secrets-only", *mode], capture_output=True, text=True
        )
        assert allowed.returncode == 0, allowed.stderr

    git("commit", "-qm", "task for studio-demo")
    head = git("rev-parse", "HEAD")
    push_feed = f"refs/heads/main {head} refs/heads/main {base}\n"
    blocked_push = subprocess.run(
        [sys.executable, SCANNER, "--pre-push"], input=push_feed, capture_output=True, text=True
    )
    assert blocked_push.returncode == 1
    assert "studio-demo" not in blocked_push.stderr.lower()
    allowed_push = subprocess.run(
        [sys.executable, SCANNER, "--pre-push", "--secrets-only"],
        input=push_feed, capture_output=True, text=True,
    )
    assert allowed_push.returncode == 0, allowed_push.stderr

    # --secrets-only MUST still block Layer 1 literal and provider regex tokens!
    (folder / "leak1.txt").write_text("found REAL-SECRET-ENTRY\n", encoding="utf-8")
    git("add", "leak1.txt")
    l1_hit = subprocess.run(
        [sys.executable, SCANNER, "--staged", "--secrets-only"], capture_output=True, text=True
    )
    assert l1_hit.returncode == 1
    assert "real-secret-entry" not in l1_hit.stderr.lower()

    (folder / "leak1.txt").write_text("token=" + TERMS[-1] + "\n", encoding="utf-8")
    git("add", "leak1.txt")
    rx_hit = subprocess.run(
        [sys.executable, SCANNER, "--staged", "--secrets-only"], capture_output=True, text=True
    )
    assert rx_hit.returncode == 1 and "yandex-oauth" in rx_hit.stderr


def test_scanner_fails_closed_when_configured_dictionary_missing_or_empty(tmp_path, monkeypatch):
    folder = tmp_path / "repo"
    folder.mkdir()
    monkeypatch.chdir(folder)
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    (folder / "ok.txt").write_text("clean\n", encoding="utf-8")
    git("add", "ok.txt")

    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(tmp_path / "does-not-exist.txt"))
    res = subprocess.run([sys.executable, SCANNER, "--staged"], capture_output=True, text=True)
    assert res.returncode == 2
    assert "not found" in res.stderr

    empty = tmp_path / "empty.txt"
    empty.write_text("# comment only\n", encoding="utf-8")
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(empty))
    res_empty = subprocess.run([sys.executable, SCANNER, "--staged"], capture_output=True, text=True)
    assert res_empty.returncode == 2
    assert "0 active rules" in res_empty.stderr
