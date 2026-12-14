"""Tests for Stage 1B public boundary gate (`check_public_boundary.py`) and `publish_public.sh`."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app import forbidden_strings

REPO_ROOT = Path(__file__).resolve().parents[1]
BOUNDARY_SCRIPT = REPO_ROOT / "scripts" / "check_public_boundary.py"
SCANNER_SCRIPT = REPO_ROOT / "scripts" / "secret_scan.py"
PUBLISH_SCRIPT = REPO_ROOT / "scripts" / "publish_public.sh"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_clean_public_repo(tmp_path: Path, name: str = "public-repo") -> tuple[Path, Path]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "test@example.invalid")

    (repo / "README.md").write_text(
        "# Demo Project\n"
        "See https://github.com/example/demo and https://api.openai.com/v1\n"
        "Local: http://127.0.0.1:8888, doc IP: 192.0.2.10, home: /home/exampleuser/work\n",
        encoding="utf-8",
    )
    (repo / ".env.example").write_text("API_KEY=your-api-key-here\n", encoding="utf-8")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copyfile(REPO_ROOT / "app" / "forbidden_strings.py", repo / "app" / "forbidden_strings.py")
    shutil.copyfile(REPO_ROOT / "app" / "publication_secrets.py", repo / "app" / "publication_secrets.py")
    (repo / "scripts").mkdir()
    shutil.copyfile(BOUNDARY_SCRIPT, repo / "scripts" / "check_public_boundary.py")
    shutil.copyfile(SCANNER_SCRIPT, repo / "scripts" / "secret_scan.py")
    shutil.copyfile(PUBLISH_SCRIPT, repo / "scripts" / "publish_public.sh")
    (repo / "scripts" / "publish_public.sh").chmod(0o755)
    (repo / ".orchestra" / "pipelines" / "default").mkdir(parents=True)
    (repo / ".orchestra" / "pipelines" / "default" / "pipeline.yaml").write_text(
        "version: 1\n", encoding="utf-8"
    )
    (repo / ".orchestra" / "kb").mkdir(parents=True)
    (repo / ".orchestra" / "kb" / "README.md").write_text("# Public KB\n", encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial public core")

    remote = tmp_path / f"{name}-origin.git"
    _git(tmp_path, "init", "--bare", "-q", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    return repo, remote


def _run_boundary(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BOUNDARY_SCRIPT), "--repo", str(repo), *extra_args],
        capture_output=True,
        text=True,
    )


def test_clean_synthetic_public_repo_passes_default_and_strict(tmp_path: Path):
    repo, _ = _make_clean_public_repo(tmp_path)
    assert _run_boundary(repo).returncode == 0
    res_strict = _run_boundary(repo, "--strict")
    assert res_strict.returncode == 0, res_strict.stderr


@pytest.mark.parametrize(
    "bad_path",
    [
        "STATE.md",
        "TODO.md",
        ".orchestra/projects.yaml",
        ".orchestra/temp-rules.yaml",
        ".orchestra/private/secret-note.md",
        ".orchestra/workers/operator.md",
        ".orchestra/tasks/T-1/report.md",
        "data/runtime.json",
        ".env.local",
        ".orchestra/unknown-file.yaml",
        "unexpected-root-note.md",
    ],
)
def test_check_public_boundary_rejects_private_and_unlisted_paths(tmp_path: Path, bad_path: str):
    repo, _ = _make_clean_public_repo(tmp_path)
    target = repo / bad_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("content\n", encoding="utf-8")
    _git(repo, "add", "-f", bad_path)
    _git(repo, "commit", "-qm", "add disallowed file")

    res = _run_boundary(repo)
    assert res.returncode == 1
    assert bad_path in res.stderr


def test_legacy_migration_waives_only_stage1_transition_and_strict_forbids_it(tmp_path: Path):
    repo, _ = _make_clean_public_repo(tmp_path)
    (repo / "TODO.md").write_text("- item\n", encoding="utf-8")
    (repo / ".orchestra" / "projects.yaml").write_text("version: 1\nprojects: []\n", encoding="utf-8")
    _git(repo, "add", "TODO.md", ".orchestra/projects.yaml")
    _git(repo, "commit", "-qm", "stage1 legacy files")

    assert _run_boundary(repo).returncode == 1
    assert _run_boundary(repo, "--allow-legacy-migration").returncode == 0
    assert _run_boundary(repo, "--strict").returncode == 1
    assert _run_boundary(repo, "--strict", "--allow-legacy-migration").returncode == 2

    # Even with --allow-legacy-migration, disallowed paths like .orchestra/tasks/ still fail!
    (repo / ".orchestra" / "tasks").mkdir(parents=True)
    (repo / ".orchestra" / "tasks" / "x.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-f", ".orchestra/tasks/x.md")
    _git(repo, "commit", "-qm", "bad task file")
    res = _run_boundary(repo, "--allow-legacy-migration")
    assert res.returncode == 1 and ".orchestra/tasks/x.md" in res.stderr


def test_check_public_boundary_catches_personal_paths_and_private_hosts_ips(tmp_path: Path):
    repo, _ = _make_clean_public_repo(tmp_path)
    # Build synthetic non-placeholder strings dynamically so this test file itself stays clean.
    personal_home = "/home/" + "realperson" + "/workspace"
    personal_opt = "/opt/" + "privatebot" + "/run"
    personal_mac = "/Users/" + "realperson" + "/notes"
    priv_ip = ".".join(("10", "42", "7", "9"))
    pub_ip = ".".join(("45", "67", "89", "10"))
    priv_host = "https://db." + "internal" + "/api"
    ssh_host = "ssh://ops@" + "prodbox.acme.net"

    (repo / "docs").mkdir()
    (repo / "docs" / "leaks.md").write_text(
        f"a: {personal_home}\n"
        f"b: {personal_opt}\n"
        f"c: {personal_mac}\n"
        f"d: {priv_ip}\n"
        f"e: {pub_ip}\n"
        f"f: {priv_host}\n"
        f"g: {ssh_host}\n",
        encoding="utf-8",
    )
    _git(repo, "add", "docs/leaks.md")
    _git(repo, "commit", "-qm", "add leaks")

    res = _run_boundary(repo)
    assert res.returncode == 1
    for line_no in range(1, 8):
        assert f"docs/leaks.md:{line_no}:" in res.stderr

    # Replace with allowed placeholders, RFC 5737 / loopback IPs, version numbers, and RFC 2606 URLs.
    (repo / "docs" / "leaks.md").write_text(
        "ok1: /home/exampleuser/app\n"
        "ok2: /opt/orchestra/venv\n"
        "ok3: /Users/exampleuser/app\n"
        "ok4: 127.0.0.1 192.0.2.55 198.51.100.7 203.0.113.99 0.0.0.0\n"
        "ok5: pkg==1.5.8.3 chrome/120.0.0.1\n"
        "ok6: https://api.example.com https://demo.example.invalid https://github.com/org/repo\n"
        "ok7: https://api.anthropic.com https://oauth2.googleapis.com socks5://127.0.0.1:1080\n",
        encoding="utf-8",
    )
    _git(repo, "add", "docs/leaks.md")
    _git(repo, "commit", "-qm", "clean docs")
    ok = _run_boundary(repo, "--strict")
    assert ok.returncode == 0, ok.stderr


def _publish_env(tmp_path: Path) -> dict[str, str]:
    l1 = tmp_path / "pub-l1.txt"
    l1.write_text("ci:secret-layer1-tok\n", encoding="utf-8")
    l2 = tmp_path / "pub-l2.txt"
    l2.write_text("ci:acmeorg\n", encoding="utf-8")
    env = dict(os.environ)
    env[forbidden_strings.ENV_VAR] = str(l1)
    env[forbidden_strings.PUBLIC_ENV_VAR] = str(l2)
    env.pop(forbidden_strings.OVERLAY_ENV_VAR, None)
    return env


def test_publish_public_dry_run_passes_clean_and_fails_closed_on_violations(tmp_path: Path):
    repo, remote = _make_clean_public_repo(tmp_path)
    env = _publish_env(tmp_path)

    # 1. Clean repo passes --dry-run and does NOT advance remote.
    ok = subprocess.run(
        ["bash", str(repo / "scripts" / "publish_public.sh"), "--dry-run"],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    assert ok.returncode == 0, ok.stderr
    assert "DRY-RUN PASSED" in ok.stdout
    assert _git(remote, "branch", "-a") == ""

    # 2. Dirty / untracked file refuses.
    (repo / "untracked.tmp").write_text("dirty\n", encoding="utf-8")
    dirty = subprocess.run(
        ["bash", str(repo / "scripts" / "publish_public.sh"), "--dry-run"],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    assert dirty.returncode != 0 and "uncommitted or untracked" in dirty.stderr
    (repo / "untracked.tmp").unlink()

    # 3. Real push on clean repo succeeds and advances remote.
    pushed = subprocess.run(
        ["bash", str(repo / "scripts" / "publish_public.sh")],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    assert pushed.returncode == 0, pushed.stderr
    remote_sha = _git(remote, "rev-parse", "refs/heads/main")
    assert remote_sha == _git(repo, "rev-parse", "refs/heads/main")

    # 4. Boundary violation (STATE.md) fails closed.
    (repo / "STATE.md").write_text("private state\n", encoding="utf-8")
    _git(repo, "add", "STATE.md")
    _git(repo, "commit", "-qm", "add state")
    bad_boundary = subprocess.run(
        ["bash", str(repo / "scripts" / "publish_public.sh"), "--dry-run"],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    assert bad_boundary.returncode != 0 and "STATE.md" in bad_boundary.stderr
    _git(repo, "reset", "--hard", remote_sha)

    # 5. Layer 2 forbidden string in an intermediate commit (removed in HEAD) still fails --pre-push!
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "note.md").write_text("mentions acmeorg\n", encoding="utf-8")
    _git(repo, "add", "docs/note.md")
    _git(repo, "commit", "-qm", "add intermediate leak")
    (repo / "docs" / "note.md").write_text("cleaned up\n", encoding="utf-8")
    _git(repo, "add", "docs/note.md")
    _git(repo, "commit", "-qm", "remove leak")
    bad_hist = subprocess.run(
        ["bash", str(repo / "scripts" / "publish_public.sh"), "--dry-run"],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    assert bad_hist.returncode != 0
    assert "acmeorg" not in bad_hist.stderr.lower()
    _git(repo, "reset", "--hard", remote_sha)

    # 6. Missing explicitly configured Layer 2 dictionary fails closed!
    broken_env = dict(env)
    broken_env[forbidden_strings.PUBLIC_ENV_VAR] = str(tmp_path / "missing-l2.txt")
    bad_dict = subprocess.run(
        ["bash", str(repo / "scripts" / "publish_public.sh"), "--dry-run"],
        cwd=repo, env=broken_env, capture_output=True, text=True,
    )
    assert bad_dict.returncode != 0 and "not found" in bad_dict.stderr
