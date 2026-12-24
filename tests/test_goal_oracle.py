"""Offline v2 evidence on synthetic Git objects and disposable test inputs."""

import copy
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from app import goal_oracle as oracle


TEST = "tests/test_feature.py"
NODE = TEST + "::test_feature"
CHECK = """from feature import value
from pathlib import Path

def test_feature():
    assert not Path('.git').exists()
    assert not Path('ignored').exists()
    assert Path('guide').read_text() == 'example'
    Path('ignored').touch()
    assert value == 2
"""


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Tester", "-c", "user.email=t@example.org", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "snapshot", "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def create(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "worker")

    def build(*, existing=False, base="value = 1", new="value = 2", test=CHECK):
        (repo / "tests").mkdir()
        (repo / "pytest.ini").write_text("[pytest]\n")
        (repo / "tests/conftest.py").write_text("")
        (repo / "feature.py").write_text(base)
        (repo / "README").write_text("example")
        (repo / "guide").symlink_to("README")
        (repo / ".gitattributes").write_text("tests/** export-ignore\n")
        (repo / ".gitignore").write_text("ignored\n")
        (repo / "ignored").touch()
        paths = ["pytest.ini", "tests/conftest.py"]
        if existing:
            (repo / TEST).write_text(test)
            paths.append(TEST)
        sha = commit(repo)
        (repo / TEST).write_text(test)
        (repo / "feature.py").write_text(new)
        head = commit(repo)
        inputs = {
            "pinned_inputs": {p: git(repo, "rev-parse", f"{sha}:{p}") for p in paths},
            "absent_at_base": [] if existing else [TEST],
        }
        # The writer owns expansion. Supply its frozen return value independently
        # of the caller's (possibly mutated) contract in these component tests.
        monkeypatch.setattr(oracle, "_resolve", lambda repo, contract: inputs)
        contract = dict(
            version=2, base_sha=sha, env="default", required=True, manifest_paths=[TEST],
            criterion="value changes", command=f".venv/bin/pytest -q {TEST}",
            **copy.deepcopy(inputs),
        )
        return dict(acceptance=contract, worktree_path=str(repo), worker_head=head)
    return build


@pytest.mark.parametrize("existing", [True, False])
def test_attributable_red_green_with_exact_test_on_both_snapshots(create, existing):
    request = create(existing=existing)
    before = copy.deepcopy(request)
    result = oracle.evaluate_candidate(**request)
    assert request == before
    assert result == {
        "worker_head": request["worker_head"], "base_sha": request["acceptance"]["base_sha"],
        "status": "passed", "reason": "", "provenance": "pinned" if existing else "author_tested",
        "candidate_status": "passed", "base_status": "failed", "exit_code": 0,
        "base_exit_code": 1, "evidence": "red_green",
    }


@pytest.mark.parametrize(("base", "evidence"), [
    ("value = 2", "invariant"), ("other_name = 2", "red_at_collection"),
])
def test_old_source_green_or_affirmative_collection_error(create, base, evidence):
    request = create(base=base)
    request["acceptance"]["command"] = f".venv/bin/python -m pytest -q {NODE}"
    result = oracle.evaluate_candidate(**request)
    assert result["status"] == "passed"
    assert result["evidence"] == evidence
    assert result["provenance"] == "author_tested"


def test_failed_candidate_never_runs_rollback(create):
    result = oracle.evaluate_candidate(**create(new="value = 0"))
    assert result["candidate_status"] == result["status"] == "failed"
    assert result["base_status"] == "skipped"
    assert result["evidence"] == "unknown"
    assert re.fullmatch("[a-f0-9]{64}", result["failure_signature"])


@pytest.mark.parametrize("change", [
    {"version": 1}, {"version": 2.0}, {"env": "other"}, {"env": {}}, {"criterion": None},
    {"base_sha": "HEAD"}, {"pinned_inputs": {}}, {"absent_at_base": ["../test.py"]},
    {"absent_at_base": []}, {"command": ""}, {"pinned_inputs": {"pytest.ini": "0" * 40}},
])
def test_no_legacy_upgrade_or_invalid_contract_execution(create, change, monkeypatch):
    request = create()
    request["acceptance"].update(change)
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    result = oracle.evaluate_candidate(**request)
    assert result["reason"] == "invalid_contract"
    assert result["candidate_status"] == "skipped"
    assert result["evidence"] == "unknown"


@pytest.mark.parametrize(("mutation", "reason"), [
    ("test", "oracle_input_mutated"), ("mode", "oracle_input_mutated"),
    ("config", "oracle_input_mutated"), ("new_hook", "oracle_input_mutated"),
    ("missing", "missing_candidate_test"), ("symlink", "missing_candidate_test"),
    ("escape", "snapshot_failed"), ("venv", "snapshot_failed"),
    ("tracked", "dirty_worktree"), ("untracked", "dirty_worktree"),
    ("staged", "dirty_worktree"), ("wrong", "worker_head_changed"),
    ("short", "invalid_worker_head"), ("future", "base_not_ancestor"),
])
def test_reject_before_execution(create, mutation, reason, monkeypatch):
    request = create(existing=mutation in {"test", "mode"})
    repo = Path(request["worktree_path"])
    if mutation == "test":
        (repo / TEST).write_text("pass")
    elif mutation == "mode":
        (repo / TEST).chmod(0o755)
    elif mutation == "config":
        (repo / "pytest.ini").write_text("[pytest]\naddopts = -x\n")
    elif mutation == "new_hook":
        (repo / "conftest.py").touch()
    elif mutation in {"missing", "symlink"}:
        (repo / TEST).unlink()
        if mutation == "symlink":
            (repo / TEST).symlink_to("../feature.py")
    elif mutation in {"escape", "venv"}:
        (repo / (".venv" if mutation == "venv" else "link")).symlink_to("../other")
    elif mutation in {"untracked", "tracked", "staged"}:
        (repo / ("new" if mutation == "untracked" else "feature.py")).write_text("changed")
        if mutation == "staged":
            git(repo, "add", "feature.py")
    elif mutation == "wrong":
        request["worker_head"] = request["acceptance"]["base_sha"]
    elif mutation == "short":
        request["worker_head"] = request["worker_head"][:10]
    elif mutation == "future":
        git(repo, "branch", "future", git(repo, "commit-tree", "HEAD^{tree}", "-m", "unrelated"))
        request["acceptance"]["base_sha"] = git(repo, "rev-parse", "future")
    if mutation in {"test", "mode", "config", "new_hook", "missing", "symlink", "escape", "venv"}:
        request["worker_head"] = commit(repo)
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    result = oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == reason
    assert result["evidence"] == "unknown"


GREEN = dict(status="passed", exit_code=0, output=f"PASSED {NODE}\n", reason="")


@pytest.mark.parametrize(("second", "reason"), [
    (dict(status="inconclusive", exit_code=None, output="", reason="timeout"), "timeout"),
    (dict(status="failed", exit_code=4, output="usage error"), "base_inconclusive"),
    (dict(status="failed", exit_code=2, output="___ ERROR collecting another.py ___"), "base_inconclusive"),
    (dict(status="failed", exit_code=1, output=f"ERROR {NODE}"), "base_inconclusive"),
    (dict(status="failed", exit_code=1, output=f"FAILED {NODE}_other"), "unattributed_failure"),
    (dict(status="failed", exit_code=127, output=f"FAILED {NODE}"), "base_inconclusive"),
    (dict(status="passed", exit_code=0, output="skipped"), "base_inconclusive"),
])
def test_tool_failures_and_unmatched_nodes_are_not_evidence(create, monkeypatch, second, reason):
    results = iter([GREEN, second])
    snapshots = []

    def run(command, cwd, *, timeout):
        assert timeout == 5
        snapshots.append(Path(cwd))
        assert (Path(cwd) / TEST).read_text() == CHECK
        return next(results)

    monkeypatch.setattr(oracle.runner, "run_command", run)
    result = oracle.evaluate_candidate(**create(), timeout=5)
    assert result["status"] == "inconclusive"
    assert result["reason"] == reason
    assert result["candidate_status"] == "passed"
    assert result["evidence"] == "unknown"
    assert "failure_signature" not in result
    assert len(set(snapshots)) == 2 and all(not path.exists() for path in snapshots)


@pytest.mark.parametrize("failure", ["timeout", "error", "drift", "skip"])
def test_failed_run_or_worker_drift_discards_evidence(create, failure, monkeypatch):
    request = create()

    def run(command, cwd, *, timeout):
        if failure == "error":
            raise RuntimeError("untrusted detail")
        if failure == "timeout":
            return dict(status="inconclusive", exit_code=None, output="untrusted detail", reason="timeout")
        if failure == "skip":
            return dict(status="passed", exit_code=0, output="PASSED unrelated.py::test_X")
        commit(Path(request["worktree_path"]))
        return GREEN

    monkeypatch.setattr(oracle.runner, "run_command", run)
    result = oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["evidence"] == "unknown"
    assert result["base_status"] == "skipped"
    assert "failure_signature" not in result
    assert "untrusted detail" not in repr(result)
    assert result["reason"] == {
        "error": "runner_error", "timeout": "timeout", "drift": "worker_head_changed",
        "skip": "candidate_inconclusive",
    }[failure]


def test_opaque_command_cannot_establish_red_green(create):
    request = create(existing=True)
    request["acceptance"].update(
        criterion="", command=".venv/bin/python3 -c 'from feature import value; assert value == 2'",
    )
    result = oracle.evaluate_candidate(**request)
    assert result["candidate_status"] == "passed"
    assert result["status"] == "inconclusive"
    assert result["reason"] == "unattributed_failure"
    assert result["evidence"] == "unknown"


def test_flaky_result_on_identical_inputs_is_inconclusive(create, monkeypatch):
    request = create(base="value = 2")
    results = iter([GREEN, dict(status="failed", exit_code=1, output=f"FAILED {NODE}")])
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: next(results))
    result = oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "base_inconclusive"
    assert result["evidence"] == "unknown"


def test_oversized_snapshot_is_rejected_before_export(create, monkeypatch):
    request = create()
    monkeypatch.setattr(oracle, "_MAX_TREE_BYTES", 1)
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    assert oracle.evaluate_candidate(**request)["reason"] == "snapshot_failed"


def test_failure_signature_follows_node_set_across_workers(create, monkeypatch, tmp_path):
    request = create()
    other = shutil.copytree(request["worktree_path"], tmp_path / "other", symlinks=True)

    def failure(worker, nodes, diagnostic):
        def run(command, cwd, *, timeout):
            output = "FAILED unrelated.py::test_X\n== short test summary info ==\n"
            output += "\n".join(f"FAILED {worker}/{node} - {diagnostic} in {cwd}" for node in nodes)
            output += f"\n{len(set(nodes))} failed in 0.1s"
            return dict(status="failed", exit_code=1, output=output)

        monkeypatch.setattr(oracle.runner, "run_command", run)
        result = oracle.evaluate_candidate(**{**request, "worktree_path": str(worker)})
        assert result["reason"] == "candidate_failed" and result["exit_code"] == 1
        assert diagnostic not in repr(result) and NODE not in repr(result)
        return result["failure_signature"]

    first = NODE + "[case - a]"
    second = NODE + "[case - b]"
    sig = failure(request["worktree_path"], [first, second], "assert 1 == 2")
    assert sig == failure(other, [second, first, second], "another diagnostic")
    assert sig != failure(other, [first], "another diagnostic")
    assert failure(other, [first], "detail A") != failure(other, [second], "detail A")


@pytest.mark.parametrize("output", [
    f"FAILED {NODE}\n2 failed in 0.1s", f"FAILED {NODE}[redacted]", f"FAILED {NODE}...",
])
def test_incomplete_node_evidence_has_no_signature(create, monkeypatch, output):
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: dict(
        status="failed", exit_code=1, output=output,
    ))
    result = oracle.evaluate_candidate(**create())
    assert "failure_signature" not in result


def test_non_pytest_signature_uses_normalized_redacted_diagnostic(create, monkeypatch):
    request = create(existing=True)
    request["acceptance"]["command"] = "check"

    def failure(text):
        def run(command, cwd, *, timeout):
            return dict(status="failed", exit_code=1, output=text.replace("<cwd>", cwd))

        monkeypatch.setattr(oracle.runner, "run_command", run)
        result = oracle.evaluate_candidate(**request)
        assert result["status"] == "failed"
        assert "mismatch" not in repr(result)
        return result.get("failure_signature")

    sig = failure("<cwd>/source: mismatch  at 0x1234 [redacted]")
    assert re.fullmatch("[a-f0-9]{64}", sig)
    assert sig == failure("<cwd>/source: mismatch\nat 0x9876 [redacted]")
    assert sig != failure("<cwd>/source: unexpected return")
    assert failure("  [redacted]\n") is None
    assert failure("") is None
