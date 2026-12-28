"""A pinned test only freezes thresholds included in the oracle's inputs."""

import os

import pytest

from app import goal_oracle, goal_writer
from tests.test_goal_oracle import commit, git


@pytest.mark.parametrize(("threshold", "status", "reason"), [
    ("unpinned", "passed", ""),
    ("manifest", "inconclusive", "oracle_input_mutated"),
    ("literal", "failed", "candidate_failed"),
])
def test_relaxing_only_the_product_limit(tmp_path, monkeypatch, threshold, status, reason):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    git(tmp_path, "init", "-q", "-b", "worker")
    limit = tmp_path / "limits.py"
    limit.write_text("LIMIT = 6\n")
    test = tmp_path / "test_metric.py"
    definition = "LIMIT = 6" if threshold == "literal" else "from limits import LIMIT"
    test.write_text(f"{definition}\n\ndef test_metric():\n    assert 9.7 <= LIMIT\n")
    base = commit(tmp_path)
    manifest = [test.name]
    if threshold == "manifest":
        manifest.append(limit.name)
    command = f".venv/bin/pytest -q {test.name}"
    inputs = goal_writer.resolve_inputs(
        repo=str(tmp_path), base_sha=base, command=command, manifest_paths=manifest,
    )
    assert set(inputs["pinned_inputs"]) == set(manifest)
    limit.write_text("LIMIT = 10\n")
    result = goal_oracle.evaluate_candidate(
        worktree_path=str(tmp_path), worker_head=commit(tmp_path),
        acceptance=dict(version=2, base_sha=base, required=True, env="default",
                        criterion="Metric at most 6", command=command, manifest_paths=manifest, **inputs),
    )
    assert (result["status"], result["reason"]) == (status, reason), result
    if threshold == "unpinned":
        assert (result["provenance"], result["evidence"]) == ("pinned", "red_green")
