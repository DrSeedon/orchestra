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
