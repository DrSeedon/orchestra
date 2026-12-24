"""Offline acceptance command and project interpreter contracts."""

import importlib
import os
from pathlib import Path
import shlex
import subprocess
import sys
import venv

import pytest

from app import acceptance, goal_oracle, goal_writer


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid", *args],
        cwd=repo, check=True, text=True, capture_output=True,
        env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout.strip()


@pytest.fixture
def project(tmp_path):
    primary = tmp_path / "main checkout"
    primary.mkdir()
    git(primary, "init", "-q", "-b", "main")
    (primary / ".gitignore").write_text(".venv/\n")
    (primary / "feature.py").write_text("value = 1\n")
    (primary / "test_feature.py").write_text(
        "from feature import value\n"
        "from project_dependency import expected\n"
        "def test_value():\n"
        "    assert value == expected\n"
    )
    git(primary, "add", ".")
    git(primary, "commit", "-qm", "base")
    worker = tmp_path / "candidate"
    git(primary, "worktree", "add", "-qb", "candidate", str(worker))
    (worker / "feature.py").write_text("value = 2\n")
    git(worker, "commit", "-qam", "candidate")
    # A worker-local venv must never be selected, even for explicit relative paths.
    local = worker / ".venv"
    (local / "bin").mkdir(parents=True)
    (local / "pyvenv.cfg").touch()
    for name in ("python", "pytest", "uv"):
        tool = local / "bin" / name
        tool.write_text("#!/bin/sh\ntouch wrong-environment\nexit 95\n")
        tool.chmod(0o755)
    return primary, worker


def install_venv(primary):
    env = primary / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
    python = env / "bin" / "python"
    packages = Path(subprocess.check_output(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True,
    ).strip())
    assert packages.is_relative_to(env)
    (packages / "project_dependency.py").write_text("expected = 2\n")
    # Reuse the installed test packages offline without introducing a .pth file.
    for name in ("pytest", "_pytest", "pluggy", "iniconfig", "packaging", "pygments"):
        (packages / name).symlink_to(Path(importlib.import_module(name).__file__).parent)
    (packages / "py.py").symlink_to(Path(importlib.import_module("py").__file__))
    return python


@pytest.mark.parametrize("prefix", [
    "uv run pytest", "uv run --frozen pytest", "uv run python -m pytest",
    "uv run --frozen python3 -m pytest", ".venv/bin/pytest", "python -m pytest",
])
def test_shared_pytest_classification_and_selectors(prefix):
    command = prefix + " -q 'tests/test_example.py::test_case[with space]'"
    parsed = acceptance.classify_command(command)
    assert parsed.pytest_index is not None
    assert parsed.argv[parsed.pytest_index:] == ["-q", "tests/test_example.py::test_case[with space]"]
    assert goal_writer._selectors(command) == {"tests/test_example.py"}
    assert goal_oracle._command(command)[1]


@pytest.mark.parametrize("command", [
    "uv run", "uv run --frozen", "uv run --frozen --frozen pytest",
    "uv run --with example pytest", "uv run --project elsewhere python",
    "uv run bash -c true", "uv run ./pytest", "uv --offline run pytest",
])
def test_unsupported_uv_rejected_at_authoring_and_execution(command, tmp_path):
    with pytest.raises(acceptance.AcceptanceCommandError, match="python -m pytest"):
        goal_writer._selectors(command)
    result = acceptance.run_command(command, str(tmp_path))
    assert result["validation_error"] == "unsupported_uv_command"
    assert result["exit_code"] is None
    assert result["guidance"] == acceptance.FIX_ACCEPTANCE_THEN_RETRY


def test_literal_arguments_opaque_commands_and_shell_contract(tmp_path):
    script = "import sys; print(sys.argv[1])"
    command = shlex.join(["uv", "run", "python", "-c", script, "pytest | $HOME && tests/fake.py"])
    assert goal_writer._selectors(command) == set()
    assert not goal_oracle._command(command)[1]
    result = acceptance.run_command(command, str(tmp_path))
    assert result["status"] == "passed" and result["output"].strip() == "pytest | $HOME && tests/fake.py"
    assert acceptance.classify_command("echo pytest tests/example.py").pytest_index is None
    assert acceptance.classify_command("bash -c 'uv run pytest'").pytest_index is None
    for tool in ("./python", "python3.11", "/custom/bin/python"):
        assert acceptance.classify_command(tool + " check.py").launch(Path("unused")) == [tool, "check.py"]
    with pytest.raises(acceptance.AcceptanceCommandError, match="literal-argv"):
        acceptance.classify_command("uv run python check.py | cat")


def test_no_project_venv_falls_back_without_using_worker_environment(project, tmp_path):
    _, worker = project
    assert acceptance.project_python(str(tmp_path)) == Path(sys.executable)
    assert acceptance.project_python(str(worker)) == Path(sys.executable)
    result = acceptance.run_command(".venv/bin/python -c 'print(42)'", str(worker))
    assert result["status"] == "passed" and result["output"].strip() == "42"
    assert not (worker / "wrong-environment").exists()


def test_linked_venv_directory_is_not_trusted(project):
    primary, worker = project
    (primary / ".venv").symlink_to(worker / ".venv")
    assert acceptance.project_python(str(worker)) == Path(sys.executable)


def test_discovery_timeout_does_not_launch_a_fallback(project, monkeypatch):
    _, worker = project

    def timeout(*args, **kwargs):
        assert 0 < kwargs["timeout"] <= 0.1
        raise subprocess.TimeoutExpired("git", kwargs["timeout"])

    monkeypatch.setattr(acceptance, "_git", timeout)
    result = acceptance.run_command("uv run python -c 'pass'", str(worker), timeout=0.1)
    assert result["reason"] == "timeout" and result["exit_code"] is None


def test_linked_project_and_export_launchers_use_real_venv(project, tmp_path, monkeypatch):
    primary, worker = project
    python = install_venv(primary)
    monkeypatch.setenv("VIRTUAL_ENV", str(worker / ".venv"))
    monkeypatch.setenv("PATH", str(worker / ".venv/bin"))
    assert acceptance.project_python(str(primary)) == python
    assert acceptance.project_python(str(worker)) == python
    script = ("import sys, project_dependency, shutil; "
              "assert shutil.which('python') == sys.executable; print(sys.executable)")
    for prefix in ("uv run --frozen python", "python3", ".venv/bin/python"):
        result = acceptance.run_command(prefix + " -c " + shlex.quote(script), str(worker))
        assert result["status"] == "passed" and result["output"].strip() == str(python)
    for prefix in ("uv run pytest", ".venv/bin/pytest", "python -m pytest"):
        result = acceptance.run_command(prefix + " -q test_feature.py", str(worker))
        assert result["status"] == "passed", result
    export = tmp_path / "export"
    goal_oracle._export(str(worker), {}, export)
    for name in ("python", "python3"):
        assert subprocess.check_output(
            [export / ".venv/bin" / name, "-c", script], cwd=export, text=True,
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        ).strip() == str(python)
    assert not (worker / "wrong-environment").exists()


@pytest.mark.parametrize("prefix", ["uv run --frozen python -m pytest", "uv run pytest"])
def test_real_venv_red_green_across_fresh_snapshots(project, prefix):
    primary, worker = project
    install_venv(primary)
    command = prefix + " -q test_feature.py::test_value"
    base = git(primary, "rev-parse", "HEAD")
    inputs = goal_writer.resolve_inputs(repo=str(primary), base_sha=base, command=command, manifest_paths=[])
    assert set(inputs["pinned_inputs"]) == {"test_feature.py"}
    contract = dict(version=2, base_sha=base, required=True, env="default", criterion="value",
                    command=command, manifest_paths=[], **inputs)
    result = goal_oracle.evaluate_candidate(
        acceptance=contract, worktree_path=str(worker), worker_head=git(worker, "rev-parse", "HEAD"),
    )
    assert result["evidence"] == "red_green", result
    assert result["provenance"] == "pinned"
    assert not (worker / "wrong-environment").exists()
