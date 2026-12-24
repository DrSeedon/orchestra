"""Private pytest adapter contract on disposable exports and local dependencies."""

import json
from pathlib import Path
import shlex
import subprocess
import sys
import venv

import pytest

from app import acceptance, goal_oracle, goal_pytest


def run_export(root, *args, python=sys.executable):
    command = shlex.join([str(python), "-I", "-B", "-S", goal_pytest.__file__, *args])
    result = acceptance.run_command(command, str(root), timeout=15)
    result["pytest_report"] = goal_pytest.read_report(root, result["exit_code"])
    return result


def test_large_suite_with_quiet_summary_and_exit_stderr(tmp_path):
    root = tmp_path / "candidate"
    root.mkdir()
    (root / "test_many.py").write_text("""
import atexit, os, pytest
atexit.register(os.write, 2, b"x" * 6000 + b"\\nexit diagnostic\\n")

@pytest.mark.parametrize("i", range(151), ids=lambda i: f"case - {i} // ...")
def test_many(i):
    assert i != 0
""")
    result = run_export(root, "-q", "-rN", "--tb=no")
    assert result["exit_code"] == 1
    assert len(result["output"]) <= 4000 and "exit diagnostic" in result["output"]
    assert "test_many" not in result["output"]
    nodes = [f"test_many.py::test_many[case - {i} // ...]" for i in range(151)]
    assert goal_oracle._nodes(result, "PASSED") == set(nodes[1:])
    assert goal_oracle._nodes(result, "FAILED") == {nodes[0]}
    assert goal_oracle._failure_signature(result, True)
    rows = [json.loads(line) for line in (tmp_path / "pytest.jsonl").read_text().splitlines()]
    assert [(r["when"], r["outcome"], r["fspath"]) for r in rows if r.get("nodeid") == nodes[0]] == [
        ("setup", "passed", "test_many.py"), ("call", "failed", "test_many.py"),
        ("teardown", "passed", "test_many.py"),
    ]


def test_editable_project_imports_both_layouts_from_export(tmp_path):
    checkout = tmp_path / "checkout"
    root = tmp_path / "candidate"
    for tree, value in [(checkout, "original"), (root, "candidate")]:
        package = tree / "src" / "sample"
        package.mkdir(parents=True)
        for module in (tree / "feature.py", package / "__init__.py"):
            module.write_text(f"value = {value!r}")
    (checkout / "only_original.py").touch()
    env = checkout / "venv"
    venv.EnvBuilder(symlinks=True, with_pip=False).create(env)
    packages = next((env / "lib").glob("python*/site-packages"))
    for name in ("pytest", "_pytest", "pluggy", "iniconfig", "packaging", "pygments"):
        module = __import__(name)
        (packages / name).symlink_to(Path(module.__file__).parent)
    (packages / "py.py").symlink_to(Path(pytest.__file__).parents[1] / "py.py")
    (packages / "editable.pth").write_text(f"{checkout}\n{checkout / 'src'}\n")
    python = env / "bin" / "python"
    subprocess.run([python, "-I", "-B", "-c",
                    "import feature, sample, only_original; assert feature.value == sample.value == 'original'"],
                   cwd=tmp_path, check=True)
    (root / "test_local.py").write_text("""
import importlib.util, os, subprocess, sys
from pathlib import Path
import feature, sample

def test_local():
    assert feature.value == sample.value == "candidate"
    for module in (feature, sample):
        assert Path(module.__file__).is_relative_to(Path.cwd())
    assert importlib.util.find_spec("only_original") is None
    assert not list(Path.cwd().rglob("*.jsonl"))
    assert not any("pytest.jsonl" in item for item in [*sys.argv, *os.environ.values()])
    assert "PYTHONSAFEPATH" not in os.environ
    subprocess.run(["python", "scripts/check.py"], check=True)
""")
    (root / "scripts").mkdir()
    (root / "scripts/helper.py").write_text("value = 1")
    (root / "scripts/check.py").write_text("from helper import value; assert value == 1")
    result = run_export(root, "-q", python=python)
    assert result["exit_code"] == 0, result["output"]
    assert goal_oracle._nodes(result, "PASSED") == {"test_local.py::test_local"}


@pytest.mark.parametrize("selector", ["", "::test_import"])
def test_collection_path_is_export_relative_with_nested_config(tmp_path, selector):
    root = tmp_path / "candidate"
    tests = root / "checks" / "sub"
    tests.mkdir(parents=True)
    (tests.parent / "pytest.ini").write_text("[pytest]\n")
    path = "checks/sub/test_import.py"
    (root / path).write_text("from feature import missing\ndef test_import(): pass")
    (root / "feature.py").touch()
    result = run_export(root, "-q", "--tb=no", "-rN", path + selector)
    assert result["exit_code"] in (2, 4)
    assert goal_oracle._collection_paths(result) == {path}
    assert not goal_oracle._nodes(result, "FAILED")


@pytest.mark.parametrize("name", ["pytest.py", "src/_pytest", "pluggy"])
def test_reserved_import_names_are_refused(tmp_path, name):
    root = tmp_path / "candidate"
    root.mkdir()
    if name.endswith(".py"):
        (root / name).touch()
    else:
        (root / name).mkdir(parents=True)
    (root / "test_example.py").write_text("def test_example(): pass")
    result = run_export(root)
    assert result["exit_code"] == 3
    assert result["pytest_report"] is None
    assert goal_oracle._status(result, True) == "inconclusive"


def test_incomplete_or_inconsistent_report_never_uses_display(tmp_path):
    root = tmp_path / "candidate"
    root.mkdir()
    (root / "test_ok.py").write_text("def test_ok(): pass")
    result = run_export(root, "-rA")
    assert result["pytest_report"] and "PASSED" in result["output"]
    path = tmp_path / "pytest.jsonl"
    content = path.read_text()
    assert goal_pytest.read_report(root, 1) is None
    assert goal_pytest.read_report(root, None) is None
    for damaged in ("", content[:-1], content + "{}\n", content.replace('"call"', '"setup"'),
                    content.splitlines(keepends=True)[-1], content[:len(content) // 2]):
        path.write_text(damaged)
        result["pytest_report"] = goal_pytest.read_report(root, 0)
        assert result["pytest_report"] is None
        assert goal_oracle._status(result, True) == "inconclusive"
        assert not goal_oracle._nodes(result, "PASSED")


@pytest.mark.parametrize("option", [
    "--password sample", "--api-key='sample with spaces'", '--secret "sample\\nmore words"',
    "--token 'sample\nmore words'", "--password sample\\ value", "--secret 'sample'\\''more'",
])
def test_redaction_retains_surrounding_diagnostics(option):
    assert acceptance.redact_diagnostic(f"before {option} after\nnext") == "before [redacted] after\nnext"


def test_real_comparison_requires_both_reports(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Tester", "-c", "user.email=t@example.org", *args],
            cwd=tmp_path, text=True,
        ).strip()

    git("init", "-q")
    test = "test_feature.py"
    (tmp_path / test).write_text("""
import atexit, os, pytest
from feature import value
atexit.register(os.write, 2, b"x" * 6000)

@pytest.mark.parametrize("i", range(151))
def test_check(i):
    assert i != 0 or value == 2
""")
    (tmp_path / "feature.py").write_text("value = 1")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "feature.py").write_text("value = 2")
    git("commit", "-qam", "candidate")
    contract = dict(version=2, base_sha=base, criterion="value changes", env="default",
                    command=f"pytest -rN -q {test}", manifest_paths=[test], required=True,
                    pinned_inputs={test: git("rev-parse", f"{base}:{test}")}, absent_at_base=[])
    request = dict(acceptance=contract, worker_head=git("rev-parse", "HEAD"),
                   worktree_path=str(tmp_path))
    result = goal_oracle.evaluate_candidate(**request)
    assert (result["status"], result["evidence"]) == ("passed", "red_green")
    assert test not in repr(result)

    for adapter in ({"check_status": "passed"}, {}):
        monkeypatch.setattr(acceptance, "run_command", lambda *a, **k: dict(
            status="passed", exit_code=0, output=f"PASSED {test}::test_check[0]", **adapter,
        ))
        result = goal_oracle.evaluate_candidate(**request)
        assert result["status"] == "inconclusive"
        assert result["evidence"] == "unknown"
