"""Contract tests for surfacing strictly validated mutated_paths on oracle_input_mutated."""

from contextlib import nullcontext
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app import db, goal_oracle, goal_writer, mailbox, task_verification as verify


OLD = "tests/unit/test_value.py"
CHECK = "from feature import value\n\ndef test_value(): assert value == 2\n"
ALT = "from feature import value\n\ndef test_value(): assert value >= 1\n"


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True, timeout=5,
    ).stdout.strip()


def _commit(repo):
    if not (repo / ".git").exists():
        _git(repo, "init", "-q", "-b", "worker")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "snapshot", "--allow-empty")
    return _git(repo, "rev-parse", "HEAD")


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

    def build(*, base=None, changes=None, required=True, selector=OLD, manifest=(),
              include_default_pins=True):
        base_files = {"pytest.ini": "[pytest]\n", "feature.py": "value = 1\n", OLD: CHECK}
        if base:
            base_files.update(base)
        before = write(base_files)
        command = f".venv/bin/python -m pytest -q {selector}"
        contract = dict(
            version=2, env="default", required=required, criterion="Return two",
            base_sha=before, command=command, manifest_paths=list(manifest),
        )
        if include_default_pins:
            contract.update(goal_writer.resolve_inputs(
                repo=str(repo), base_sha=before, command=command, manifest_paths=list(manifest),
            ))
        else:
            contract["pinned_inputs"] = {}
            contract["absent_at_base"] = []
        head = write({"feature.py": "value = 2\n", **(changes or {})})
        return dict(acceptance=contract, worktree_path=str(repo), worker_head=head)

    return build


def _raw_oracle_row(base_sha="a" * 40, worker_head="b" * 40):
    return {"worker_head": worker_head, "target_sha": base_sha}


def _raw_oracle_result(reason="oracle_input_mutated", status="inconclusive",
                       candidate_status="skipped", **extra):
    payload = {
        "worker_head": "b" * 40,
        "base_sha": "a" * 40,
        "status": status,
        "reason": reason,
        "provenance": "unknown",
        "candidate_status": candidate_status,
        "base_status": "skipped",
        "exit_code": None,
        "base_exit_code": None,
        "evidence": "unknown",
    }
    payload.update(extra)
    return payload


def test_pinned_file_modification_reports_mutated_paths(candidate):
    request = candidate(changes={OLD: ALT}, required=True)
    with pytest.raises(ValueError, match="^oracle_input_mutated$") as exc_info:
        goal_writer.selection(request["worktree_path"], request["worker_head"], request["acceptance"])
    assert isinstance(exc_info.value, goal_writer.OracleInputMutatedError)
    assert exc_info.value.mutated_paths == (OLD,)

    result = goal_oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "oracle_input_mutated"
    assert result["mutated_paths"] == [OLD]


def test_new_support_file_without_pins_reports_mutated_paths(candidate, monkeypatch):
    helper = "tests/unit/helper_mod.py"
    request = candidate(changes={helper: "VALUE = 2\n"}, required=False, include_default_pins=False)
    monkeypatch.setattr(
        goal_oracle, "_resolve",
        lambda _repo, _contract: {"pinned_inputs": {}, "absent_at_base": []},
    )
    assert request["acceptance"]["pinned_inputs"] == {}

    result = goal_oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "oracle_input_mutated"
    assert result["mutated_paths"] == [helper]


def test_modified_support_file_reports_mutated_paths(candidate):
    helper = "tests/helpers.py"
    request = candidate(base={helper: "VALUE = 1\n"}, changes={helper: "VALUE = 2\n"}, required=False)

    result = goal_oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "oracle_input_mutated"
    assert result["mutated_paths"] == [helper]


@pytest.mark.parametrize("config_path", ["pytest.ini", "pyproject.toml"])
def test_ancestor_config_modification_reports_mutated_paths(candidate, config_path):
    request = candidate(
        base={config_path: "[pytest]\n"},
        changes={config_path: "[pytest]\naddopts = -q\n"},
        required=False,
    )
    result = goal_oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "oracle_input_mutated"
    assert result["mutated_paths"] == [config_path]


def test_multiple_mutated_files_collected_sorted_and_capped(candidate):
    helpers = {f"tests/unit/helper_{i:02d}.py": f"X = {i}\n" for i in range(25)}
    changes = {OLD: ALT, "pytest.ini": "[pytest]\naddopts = -x\n", **helpers}
    request = candidate(changes=changes, required=True)

    expected_all = tuple(sorted(changes))
    with pytest.raises(goal_writer.OracleInputMutatedError, match="^oracle_input_mutated$") as exc_info:
        goal_writer.selection(request["worktree_path"], request["worker_head"], request["acceptance"])
    assert exc_info.value.mutated_paths == expected_all

    result = goal_oracle.evaluate_candidate(**request)
    assert result["reason"] == "oracle_input_mutated"
    assert len(result["mutated_paths"]) == 20
    assert result["mutated_paths"] == list(expected_all[:20])


def test_snapshots_pin_mismatch_collects_all_mutated_pins(candidate, monkeypatch):
    helper = "tests/unit/helper.py"
    request = candidate(base={helper: "X = 1\n"}, changes={OLD: ALT, helper: "X = 2\n"}, required=True)
    fake_selection = goal_writer.TestSelection(targets={OLD}, added=set(), modified=set())
    monkeypatch.setattr(goal_writer, "selection", lambda *a, **k: fake_selection)

    result = goal_oracle.evaluate_candidate(**request)
    assert result["reason"] == "oracle_input_mutated"
    assert result["mutated_paths"] == sorted([OLD, helper])


def test_legacy_value_error_without_mutated_paths_is_supported(candidate, monkeypatch):
    request = candidate()
    monkeypatch.setattr(
        goal_writer, "selection",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("oracle_input_mutated")),
    )
    result = goal_oracle.evaluate_candidate(**request)
    assert result["reason"] == "oracle_input_mutated"
    assert "mutated_paths" not in result


def test_other_refusals_and_passing_results_omit_mutated_paths(candidate):
    passed = candidate()
    passed_result = goal_oracle.evaluate_candidate(**passed)
    assert passed_result["status"] == "passed"
    assert "mutated_paths" not in passed_result

    refused = candidate(changes={"feature.py": "value = 0\n"})
    refused_result = goal_oracle.evaluate_candidate(**refused)
    assert refused_result["reason"] == "candidate_failed"
    assert "mutated_paths" not in refused_result


def test_task_verification_execute_persists_and_returns_mutated_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    db.init_db()

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=topic")
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_check.py").write_text(CHECK)
    (repo / "feature.py").write_text("value = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")
    base = _git(repo, "rev-parse", "HEAD")

    command = ".venv/bin/python -m pytest -q tests/test_check.py"
    inputs = goal_writer.resolve_inputs(
        repo=str(repo), base_sha=base, command=command, manifest_paths=["tests/test_check.py"],
    )
    (repo / "feature.py").write_text("value = 2\n")
    (repo / "tests" / "test_check.py").write_text(ALT)
    (repo / "tests" / "helper.py").write_text("X = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "candidate mutates test and helper")
    head = _git(repo, "rev-parse", "HEAD")

    scope = str(repo)
    acceptance = dict(
        version=2, revision=1, env="default", base_sha=base, criterion="check",
        command=command, manifest_paths=["tests/test_check.py"], required=True,
        absent_at_base=inputs["absent_at_base"], pinned_inputs=inputs["pinned_inputs"],
        updated_by=dict(session_id="parent", role="orchestrator", scope=scope, name="parent"),
    )
    record = dict(id=str(uuid4()), revision="a" * 64, acceptance=acceptance, status="in_progress")
    oracle_json = json.dumps({k: v for k, v in acceptance.items() if k != "command"})
    with db._conn() as conn:
        conn.execute(
            "INSERT INTO tm_projects(id,name,canonical_id,scope,created_at) VALUES ('p','p','project',?,'now')",
            (scope,),
        )
        conn.execute(
            """INSERT INTO tm_tasks(project_id,stable_id,par_number,ref_prefix,title,status,
               worker_session_id,task_revision,acceptance_command,acceptance_oracle_json,created_at,updated_at)
               VALUES ('p',?,1,'V','test','in_progress','worker',?,?,?,'now','now')""",
            (record["id"], record["revision"], command, oracle_json),
        )
        for name in ("worker", "parent"):
            parent = name == "parent"
            conn.execute(
                """INSERT INTO sessions(id,name,scope,cwd,model,status,worktree_path,branch,
                   task_id,role,is_orchestrator,parent_id,created_at)
                   VALUES(?,?,?,'','synthetic','idle',?,'topic','V-1',?,?,?,'now')""",
                (name, name, scope, scope, "orchestrator" if parent else "worker",
                 int(parent), "" if parent else "parent"),
            )
    db.task_run_receipt_open(
        session_id="worker", worker_name="worker", task_id="V-1", scope=scope,
        task_stable_id=record["id"], task_snapshot_ref="snapshot",
    )
    runtime = SimpleNamespace(operation=nullcontext, store=SimpleNamespace(get=Mock(return_value=record)))
    monkeypatch.setattr(verify, "active_runtime", lambda: runtime)
    monkeypatch.setattr(verify, "_enabled", lambda: True)
    monkeypatch.setattr(mailbox, "wake_recipient", AsyncMock())

    operation_id = verify._admit("parent", "worker", submit=False)[0]["operation_id"]
    verify._execute(operation_id)
    receipt = verify.read("parent", operation_id)

    assert receipt["state"] == "completed"
    assert receipt["stale"] is False
    assert receipt["result"]["reason"] == "oracle_input_mutated"
    assert receipt["result"]["mutated_paths"] == ["tests/helper.py", "tests/test_check.py"]
    assert receipt["worker_head"] == head


@pytest.mark.parametrize("bad_paths", [
    ["/etc/passwd"],
    ["~/.ssh/id_rsa"],
    ["tests/../secret.py"],
    ["../secret.py"],
    ["./tests/test_a.py"],
    ["tests/./test_a.py"],
    ["."],
    [".."],
    ["tests//test_a.py"],
    ["tests/dir/"],
    ["tests\\test_a.py"],
    ["tests/a\x00b.py"],
    ["tests/a\nb.py"],
    ["tests/a\x7fb.py"],
    [""],
    ["a" * 241],
    [f"tests/f_{i}.py" for i in range(21)],
    "tests/test_a.py",
    ("tests/test_a.py",),
    {"path": "tests/test_a.py"},
    [123],
    [None],
])
def test_result_rejects_invalid_mutated_paths(bad_paths):
    raw = _raw_oracle_result(mutated_paths=bad_paths)
    with pytest.raises(verify.Refused, match="^invalid_oracle_result$"):
        verify._result(raw, _raw_oracle_row())


@pytest.mark.parametrize("reason,status,candidate_status", [
    ("", "passed", "passed"),
    ("candidate_failed", "failed", "failed"),
    ("missing_candidate_test", "inconclusive", "skipped"),
    ("invalid_contract", "inconclusive", "skipped"),
])
def test_result_rejects_mutated_paths_for_other_reasons(reason, status, candidate_status):
    raw = _raw_oracle_result(
        reason=reason, status=status, candidate_status=candidate_status,
        mutated_paths=["tests/test_a.py"],
    )
    with pytest.raises(verify.Refused, match="^invalid_oracle_result$"):
        verify._result(raw, _raw_oracle_row())


def test_result_accepts_omitted_and_normalizes_valid_mutated_paths():
    row = _raw_oracle_row()

    omitted = verify._result(_raw_oracle_result(), row)
    assert omitted["reason"] == "oracle_input_mutated"
    assert "mutated_paths" not in omitted

    with_none = verify._result(_raw_oracle_result(mutated_paths=None), row)
    assert "mutated_paths" not in with_none

    normalized = verify._result(
        _raw_oracle_result(mutated_paths=["tests/z.py", "pytest.ini", "tests/z.py"]),
        row,
    )
    assert normalized["mutated_paths"] == ["pytest.ini", "tests/z.py"]

    boundary = verify._result(
        _raw_oracle_result(mutated_paths=["a" * 240] + [f"tests/f_{i}.py" for i in range(19)]),
        row,
    )
    assert len(boundary["mutated_paths"]) == 20
