"""Exercise the actual scanner process against isolated Git indexes and commits."""

import gzip
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from app import forbidden_strings

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "scripts" / "secret_scan.py"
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


def _init_repo(path: Path, *, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.check_call(["git", "-C", str(path), "init", "-q", "-b", branch])
    subprocess.check_call(["git", "-C", str(path), "config", "user.name", "Fixture"])
    subprocess.check_call(["git", "-C", str(path), "config", "user.email", "test@example.invalid"])


def _git_at(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def test_pre_push_external_private_repo_scope_and_ranges(tmp_path):
    """External private repo skips Layer 2, still blocks Layer 1/regexes with accurate stderr,
    and --pre-push scans only the pushed commit range across existing/new/delete ref cases."""
    zero = "0" * 40
    l1_term = "ci:synthetic-l1-credential"
    l2_term = "ci:example-public-brand"
    token = "y0_" + "Z" * 40

    # Isolated core (public) repo hosting the scanner and both dictionaries.
    core = tmp_path / "example-org" / "public-core"
    _init_repo(core)
    for rel in (
        "app/__init__.py",
        "app/forbidden_strings.py",
        "app/publication_secrets.py",
        "scripts/secret_scan.py",
    ):
        dst = core / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dst)
    sec_dir = core / "data" / "secrets"
    sec_dir.mkdir(parents=True)
    (sec_dir / "forbidden-strings.txt").write_text(l1_term + "\n", encoding="utf-8")
    (sec_dir / "public-forbidden-strings.txt").write_text(l2_term + "\n", encoding="utf-8")
    _git_at(core, "add", "app", "scripts")
    _git_at(core, "commit", "-qm", "core base")

    # Separate external private repo + bare origin remote.
    remote = tmp_path / "example-org" / "private-repo.git"
    subprocess.check_call(["git", "init", "-q", "--bare", str(remote)])
    priv = tmp_path / "example-org" / "private-repo"
    _init_repo(priv)
    _git_at(priv, "remote", "add", "origin", str(remote))
    (priv / "history.txt").write_text("historical SYNTHETIC-L1-CREDENTIAL\n", encoding="utf-8")
    _git_at(priv, "add", "history.txt")
    _git_at(priv, "commit", "-qm", "already pushed historical commit")
    _git_at(priv, "push", "-q", "-u", "origin", "main")
    pushed_base = _git_at(priv, "rev-parse", "HEAD")

    # Isolated env mirroring real `git push` hook invocation (GIT_PREFIX exported).
    base_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_PREFIX": "",
        forbidden_strings.PUBLIC_ENV_VAR: str(sec_dir / "public-forbidden-strings.txt"),
    }
    scanner = [sys.executable, "-I", "-S", str(core / "scripts" / "secret_scan.py")]

    # 1. Existing branch push with Layer 2 term only -> allowed in private repo;
    #    already-pushed historical Layer 1 commit is outside remote_sha..local_sha.
    (priv / "notes.txt").write_text("mentions Example-Public-Brand\n", encoding="utf-8")
    _git_at(priv, "add", "notes.txt")
    _git_at(priv, "commit", "-qm", "example-public-brand update")
    l2_head = _git_at(priv, "rev-parse", "HEAD")
    res_priv_l2 = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=priv,
        env=base_env,
        input=f"refs/heads/main {l2_head} refs/heads/main {pushed_base}\n",
        capture_output=True,
        text=True,
    )
    assert res_priv_l2.returncode == 0, res_priv_l2.stderr

    # 2. Explicit --public on private repo STILL blocks Layer 2 and says "Репозиторий публичный".
    res_priv_forced_pub = subprocess.run(
        [*scanner, "--pre-push", "--public"],
        cwd=priv,
        env=base_env,
        input=f"refs/heads/main {l2_head} refs/heads/main {pushed_base}\n",
        capture_output=True,
        text=True,
    )
    assert res_priv_forced_pub.returncode == 1
    assert "Репозиторий публичный" in res_priv_forced_pub.stderr
    assert "example-public-brand" not in res_priv_forced_pub.stderr.lower()

    # 3. Private repo STILL blocks Layer 1 and provider regexes WITHOUT claiming it is public.
    (priv / "leak.txt").write_text("val=SYNTHETIC-L1-CREDENTIAL\n", encoding="utf-8")
    _git_at(priv, "add", "leak.txt")
    _git_at(priv, "commit", "-qm", "add l1")
    l1_head = _git_at(priv, "rev-parse", "HEAD")
    res_priv_l1 = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=priv,
        env=base_env,
        input=f"refs/heads/main {l1_head} refs/heads/main {l2_head}\n",
        capture_output=True,
        text=True,
    )
    assert res_priv_l1.returncode == 1
    assert "forbidden-string" in res_priv_l1.stderr
    assert "synthetic-l1-credential" not in res_priv_l1.stderr.lower()
    assert "Репозиторий публичный" not in res_priv_l1.stderr
    assert "приватный" in res_priv_l1.stderr

    (priv / "leak.txt").write_text(f"token={token}\n", encoding="utf-8")
    _git_at(priv, "add", "leak.txt")
    _git_at(priv, "commit", "-qm", "add token")
    tok_head = _git_at(priv, "rev-parse", "HEAD")
    res_priv_tok = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=priv,
        env=base_env,
        input=f"refs/heads/main {tok_head} refs/heads/main {l1_head}\n",
        capture_output=True,
        text=True,
    )
    assert res_priv_tok.returncode == 1
    assert "yandex-oauth" in res_priv_tok.stderr
    assert token not in res_priv_tok.stderr
    assert "Репозиторий публичный" not in res_priv_tok.stderr
    assert "приватный" in res_priv_tok.stderr

    # 4. New branch push (remote_sha == ZERO): already-remote historical commit is skipped;
    #    new unpushed secret commit on the branch is blocked.
    res_new_clean = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=priv,
        env=base_env,
        input=f"refs/heads/clean-topic {pushed_base} refs/heads/clean-topic {zero}\n",
        capture_output=True,
        text=True,
    )
    assert res_new_clean.returncode == 0, res_new_clean.stderr

    res_new_bad = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=priv,
        env=base_env,
        input=f"refs/heads/bad-topic {tok_head} refs/heads/bad-topic {zero}\n",
        capture_output=True,
        text=True,
    )
    assert res_new_bad.returncode == 1
    assert "yandex-oauth" in res_new_bad.stderr
    assert "Репозиторий публичный" not in res_new_bad.stderr

    # 5. Delete ref (local_sha == ZERO) skips scanning even when remote_sha had Layer 1 secret.
    res_delete = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=priv,
        env=base_env,
        input=f"(delete) {zero} refs/heads/main {pushed_base}\n",
        capture_output=True,
        text=True,
    )
    assert res_delete.returncode == 0, res_delete.stderr

    # 6. Core public repo (without --public) STILL enforces Layer 2 and prints "Репозиторий публичный".
    core_base = _git_at(core, "rev-parse", "HEAD")
    (core / "public_note.txt").write_text("Example-Public-Brand\n", encoding="utf-8")
    _git_at(core, "add", "public_note.txt")
    _git_at(core, "commit", "-qm", "public doc")
    core_head = _git_at(core, "rev-parse", "HEAD")
    res_core = subprocess.run(
        [*scanner, "--pre-push"],
        cwd=core,
        env=base_env,
        input=f"refs/heads/main {core_head} refs/heads/main {core_base}\n",
        capture_output=True,
        text=True,
    )
    assert res_core.returncode == 1
    assert "public-forbidden-string" in res_core.stderr
    assert "Репозиторий публичный" in res_core.stderr
    assert "example-public-brand" not in res_core.stderr.lower()

    # 7. Direct file path scan uses neutral stderr wording (neither public nor private repo claim).
    plain_file = tmp_path / "standalone.txt"
    plain_file.write_text(f"token={token}\n", encoding="utf-8")
    res_plain = subprocess.run(
        [*scanner, str(plain_file)],
        cwd=priv,
        env=base_env,
        input="",
        capture_output=True,
        text=True,
    )
    assert res_plain.returncode == 1
    assert "Репозиторий публичный" not in res_plain.stderr
    assert "Репозиторий приватный" not in res_plain.stderr
    assert "yandex-oauth" in res_plain.stderr
