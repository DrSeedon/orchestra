"""Git-backed proof levels for selected, authored and supporting inputs."""
import json
from types import SimpleNamespace
import subprocess

import pytest

from app import goal_merge, goal_oracle, goal_writer, task_verification


OLD = "tests/unit/test_value.py"
NEW = "tests/unit/nested/test_extra.py"
CHECK = "from feature import value\n\ndef test_value(): assert value == 2\n"
STEADY = "def test_steady(): assert True\n"


def _commit(repo):
    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            cwd=repo, check=True, capture_output=True, text=True, timeout=5,
        ).stdout.strip()

    if not (repo / ".git").exists():
        git("init", "-q", "-b", "worker")
    git("add", ".")
    git("commit", "-qm", "snapshot")
    return git("rev-parse", "HEAD")


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "project"

    def write(files):
        for name, content in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        return _commit(repo)

    def build(selector=OLD, *, base=None, changes=None, required=False, manifest=()):
        before = write({"pytest.ini": "[pytest]\n", "feature.py": "value = 1\n", OLD: CHECK, **(base or {})})
        command = f".venv/bin/python -m pytest -q {selector}"
        contract = dict(version=2, env="default", required=required, criterion="Return two",
                        base_sha=before, command=command, manifest_paths=list(manifest))
        contract.update(goal_writer.resolve_inputs(repo=str(repo), base_sha=before,
                                                  command=command, manifest_paths=list(manifest)))
        head = write({"feature.py": "value = 2\n", **(changes or {})})
        return dict(acceptance=contract, worktree_path=str(repo), worker_head=head)
    return build


def _gate(monkeypatch, request, result):
    # Exercise the durable result boundary and re-derive selection from the
    # exact committed HEAD. The assignment lock is covered by the ledger tests.
    subject = SimpleNamespace(worker={"worktree_path": request["worktree_path"]})
    monkeypatch.setattr(task_verification, "_current", lambda *_: (subject, request["acceptance"]))
    row = dict(verification_kind="gate_verify", mode="gate_verify", subject_kind="implementation",
               status="completed", verdict_value="passed", requested_by_session_id="parent",
               scope="project", task_stable_id="task", worker_head=request["worker_head"],
               target_sha=request["acceptance"]["base_sha"])
    row["result"] = json.dumps(task_verification._result(result, row))
    _, source, evidence, independent = task_verification._passing_gate(
        None, row, "parent", "project", "task",
    )
    return goal_merge.result({"gate": dict(provenance=source, evidence=evidence,
                                           independent=independent, receipt_id="receipt")})


@pytest.mark.parametrize("red", ["existing", "new"])
@pytest.mark.parametrize("selector", [f"{OLD} {NEW}", "tests", "./tests/unit/", "."])
def test_mixed_attribution_on_either_side(candidate, monkeypatch, red, selector):
    request = candidate(selector, base={OLD: CHECK if red == "existing" else STEADY},
                        changes={NEW: STEADY if red == "existing" else CHECK})
    result = goal_oracle.evaluate_candidate(**request)
    assert (result["status"], result["provenance"], result["evidence"]) == (
        "passed", "author_tested", "red_green",
    )
    gate = _gate(monkeypatch, request, result)
    assert gate["check_status"] == "author_tested" and not gate["independent"]
    with pytest.raises(task_verification.Refused):
        _gate(monkeypatch, request, dict(result, provenance="pinned"))


def test_separate_pinned_selection_does_not_run_new_sibling(candidate, monkeypatch):
    request = candidate(changes={NEW: "raise RuntimeError('unselected')\n"}, required=True)
    result = goal_oracle.evaluate_candidate(**request)
    assert result["provenance"] == "pinned" and result["evidence"] == "red_green"
    assert _gate(monkeypatch, request, result)["independent"]


def test_directory_manifest_with_no_explicit_selector(candidate, monkeypatch):
    request = candidate("", manifest=["tests/unit"], changes={NEW: STEADY})
    result = goal_oracle.evaluate_candidate(**request)
    assert result["evidence"] == "red_green" and result["provenance"] == "author_tested"
    assert not _gate(monkeypatch, request, result)["independent"]


def test_config_and_selector_option_values_never_become_mutable_tests(candidate):
    config = "tests/test_settings.py"
    selector = f"-c {config} --basetemp tests/tmp -k 'test_value' {OLD}"
    request = candidate(selector, base={config: "[pytest]\n"}, changes={config: "[pytest]\naddopts=-x\n"})
    assert set(request["acceptance"]["pinned_inputs"]) == {OLD, config, "pytest.ini"}
    assert goal_oracle.evaluate_candidate(**request)["reason"] == "oracle_input_mutated"


@pytest.mark.parametrize("selector", [OLD, "tests/unit"])
def test_optional_extension_needs_exact_failure_in_modified_file(candidate, monkeypatch, selector):
    request = candidate(selector, base={OLD: STEADY}, changes={OLD: STEADY + CHECK})
    result = goal_oracle.evaluate_candidate(**request)
    assert (result["status"], result["provenance"], result["evidence"]) == (
        "passed", "author_tested", "red_green",
    )
    assert not _gate(monkeypatch, request, result)["independent"]
    for source, evidence, status, code in [
        ("pinned", "red_green", "failed", 1), ("author_tested", "invariant", "passed", 0),
        ("author_tested", "red_at_collection", "failed", 2),
    ]:
        with pytest.raises(task_verification.Refused):
            _gate(monkeypatch, request, dict(result, provenance=source, evidence=evidence,
                                             base_status=status, base_exit_code=code))


@pytest.mark.parametrize("variant", ["required", "invariant", "collection", "unrelated_red", "opaque"])
def test_mutation_without_strict_attribution_is_refused(candidate, variant):
    selector = "tests" if variant == "unrelated_red" else OLD
    base = {"feature.py": "other = 1\n"} if variant == "collection" else {}
    changes = {OLD: STEADY + CHECK if variant == "collection" else STEADY}
    if variant == "unrelated_red":
        base[NEW] = CHECK
    request = candidate(selector, base=base, changes=changes, required=variant == "required",
                        manifest=[OLD] if variant == "opaque" else [])
    if variant == "opaque":
        request["acceptance"]["command"] = ".venv/bin/python -c 'from feature import value; assert value == 2'"
    result = goal_oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive" and result["evidence"] == "unknown"
    if variant == "required":
        assert result["reason"] == "oracle_input_mutated"
    if variant == "unrelated_red":
        assert result["reason"] == "unattributed_failure"


@pytest.mark.parametrize("path", [
    "tests/__init__.py", "tests/unit/__init__.py", "tests/helpers.py",
    "tests/support/common.py", "tests/unit/nested/helpers.py",
    "tests/conftest.py", "tests/unit/nested/conftest.py", "tests/unit/pytest.ini", "pyproject.toml",
])
@pytest.mark.parametrize("existing", [True, False])
def test_protected_support_cannot_change_or_appear(candidate, monkeypatch, path, existing):
    request = candidate(base={path: "# original\n"} if existing else {}, changes={path: "# changed\n"})
    assert (path in request["acceptance"]["pinned_inputs"]) is existing
    monkeypatch.setattr(goal_oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    assert goal_oracle.evaluate_candidate(**request)["reason"] == "oracle_input_mutated"
    with pytest.raises(ValueError, match="oracle_input_mutated"):
        goal_writer.selection(request["worktree_path"], request["worker_head"], request["acceptance"])


def test_pinned_collection_is_never_independent(candidate, monkeypatch):
    request = candidate(base={"feature.py": "other = 1\n"})
    result = goal_oracle.evaluate_candidate(**request)
    assert (result["status"], result["provenance"], result["evidence"]) == (
        "passed", "pinned", "red_at_collection",
    )
    for code in (2, 4):
        gate = _gate(monkeypatch, request, dict(result, base_exit_code=code))
        assert not gate["independent"] and gate["check_status"] == "red_at_collection"
    with pytest.raises(task_verification.Refused):
        _gate(monkeypatch, request, dict(result, base_exit_code=1))
