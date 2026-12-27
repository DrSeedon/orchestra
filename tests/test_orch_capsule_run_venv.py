"""Regression tests for automatic virtualenv re-exec in scripts/orch-capsule-run."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from app import db


REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "scripts" / "orch-capsule-run"


def _make_stub_python(path: Path, record_file: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        f'RECORD="{record_file}"\n'
        'printf \'%s\\n\' "$0" > "$RECORD"\n'
        'printf \'%s\\n\' "${ORCH_CAPSULE_VENV_REEXEC-}" >> "$RECORD"\n'
        'for arg in "$@"; do\n'
        '  printf \'%s\\n\' "$arg" >> "$RECORD"\n'
        'done\n'
        'printf \'{"status":"stub_ok"}\\n\'\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _make_temp_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    repo_dir = tmp_path / name
    scripts_dir = repo_dir / "scripts"
    scripts_dir.mkdir(parents=True)
    cli_copy = scripts_dir / "orch-capsule-run"
    shutil.copy2(CLI, cli_copy)
    cli_copy.chmod(0o755)
    return repo_dir, cli_copy


def _bare_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
    }
    env.update(extra)
    return env


def test_reexecs_unresolved_venv_python_via_symlink_and_preserves_args(tmp_path):
    repo_dir, cli_copy = _make_temp_repo(tmp_path)
    record_file = tmp_path / "exec_record.txt"
    venv_python = repo_dir / ".venv" / "bin" / "python"
    _make_stub_python(venv_python, record_file)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    symlink = bin_dir / "orch-capsule-run"
    symlink.symlink_to(cli_copy)

    # -S skips site-packages so importlib.util.find_spec("httpx") is None
    proc = subprocess.run(
        [sys.executable, "-S", str(symlink), "exec", "sample-skill", "--in", '{"k": "v with spaces"}'],
        capture_output=True,
        text=True,
        env=_bare_env(tmp_path),
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr} stdout={proc.stdout}"
    assert json.loads(proc.stdout) == {"status": "stub_ok"}
    lines = record_file.read_text(encoding="utf-8").splitlines()
    assert lines == [
        str(venv_python),
        "1",
        str(cli_copy.resolve()),
        "exec",
        "sample-skill",
        "--in",
        '{"k": "v with spaces"}',
    ]


def test_reexec_sentinel_prevents_loop(tmp_path):
    repo_dir, cli_copy = _make_temp_repo(tmp_path)
    (repo_dir / "app").symlink_to(REPO / "app")
    record_file = tmp_path / "exec_record.txt"
    _make_stub_python(repo_dir / ".venv" / "bin" / "python", record_file)

    proc = subprocess.run(
        [sys.executable, "-S", str(cli_copy), "list"],
        capture_output=True,
        text=True,
        env=_bare_env(tmp_path, ORCH_CAPSULE_VENV_REEXEC="1", ORCHESTRA_SKILLCACHE_CONFIG=""),
        timeout=20,
        check=False,
    )
    assert not record_file.exists(), "stub venv python must not be invoked when sentinel is already set"
    assert proc.returncode != 0
    assert "ModuleNotFoundError" in proc.stderr


def test_no_reexec_when_httpx_is_importable(tmp_path):
    repo_dir, cli_copy = _make_temp_repo(tmp_path)
    record_file = tmp_path / "exec_record.txt"
    _make_stub_python(repo_dir / ".venv" / "bin" / "python", record_file)

    proc = subprocess.run(
        [sys.executable, str(cli_copy), "run"],
        input=json.dumps({"action": "run"}),
        capture_output=True,
        text=True,
        env=_bare_env(tmp_path),
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr} stdout={proc.stdout}"
    assert json.loads(proc.stdout) == {"status": "revoked"}
    assert not record_file.exists(), "must not re-exec when httpx is already importable"


def test_reexec_linked_worktree_falls_back_to_common_root_venv(tmp_path):
    common_root = tmp_path / "common"
    wt_gitdir = common_root / ".git" / "worktrees" / "wt"
    wt_gitdir.mkdir(parents=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    record_file = tmp_path / "exec_record.txt"
    common_venv_python = common_root / ".venv" / "bin" / "python"
    _make_stub_python(common_venv_python, record_file)

    wt_root, wt_cli = _make_temp_repo(tmp_path, name="wt")
    (wt_root / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-S", str(wt_cli), "list", "--scope", "vps"],
        capture_output=True,
        text=True,
        env=_bare_env(tmp_path),
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr} stdout={proc.stdout}"
    assert json.loads(proc.stdout) == {"status": "stub_ok"}
    lines = record_file.read_text(encoding="utf-8").splitlines()
    assert lines == [
        str(common_venv_python),
        "1",
        str(wt_cli.resolve()),
        "list",
        "--scope",
        "vps",
    ]


def test_end_to_end_list_succeeds_from_python_without_httpx(tmp_path):
    repo_dir, cli_copy = _make_temp_repo(tmp_path, name="live_repo")
    (repo_dir / "app").symlink_to(REPO / "app")

    venv_python = repo_dir / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    venv_python.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    symlink = bin_dir / "orch-capsule-run"
    symlink.symlink_to(cli_copy)

    db_path = tmp_path / "orch.sqlite"
    db.init_db(db_path)
    cfg_path = tmp_path / "skillcache.json"
    cfg_path.write_text(json.dumps({"private_dir": str(tmp_path / "priv"), "scopes": {}, "grants": {}}))
    cfg_path.chmod(0o600)

    env = _bare_env(
        tmp_path,
        ORCHESTRA_DB_PATH=str(db_path),
        ORCHESTRA_SKILLCACHE_CONFIG=str(cfg_path),
    )

    proc = subprocess.run(
        [sys.executable, "-S", str(symlink), "list", "--scope", "vps"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr} stdout={proc.stdout}"
    assert json.loads(proc.stdout) == {"capsules": [], "active_count": 0}


def test_system_python_invoking_repo_cli_list(tmp_path):
    sys_python = Path("/usr/bin/python3")
    if not sys_python.is_file() or not os.access(sys_python, os.X_OK):
        return
    probe = subprocess.run(
        [str(sys_python), "-c", "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('httpx') is None else 1)"],
        capture_output=True,
        text=True,
        env=_bare_env(tmp_path),
        timeout=10,
        check=False,
    )
    if probe.returncode != 0:
        return

    db_path = tmp_path / "orch.sqlite"
    db.init_db(db_path)
    cfg_path = tmp_path / "skillcache.json"
    cfg_path.write_text(json.dumps({"private_dir": str(tmp_path / "priv"), "scopes": {}, "grants": {}}))
    cfg_path.chmod(0o600)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    symlink = bin_dir / "orch-capsule-run"
    symlink.symlink_to(CLI)

    env = _bare_env(
        tmp_path,
        ORCHESTRA_DB_PATH=str(db_path),
        ORCHESTRA_SKILLCACHE_CONFIG=str(cfg_path),
    )

    proc = subprocess.run(
        [str(sys_python), str(symlink), "list", "--scope", "vps"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr} stdout={proc.stdout}"
    assert json.loads(proc.stdout) == {"capsules": [], "active_count": 0}
