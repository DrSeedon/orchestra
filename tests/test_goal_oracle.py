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


def _make_contract(repo: Path, base_sha: str, manifest_paths: list[str], command: str) -> dict:
    from app.goal_writer import resolve_inputs

    inputs = resolve_inputs(repo=str(repo), base_sha=base_sha, command=command, manifest_paths=manifest_paths)
    return dict(
        version=2, base_sha=base_sha, env="default", required=True,
        manifest_paths=manifest_paths, criterion="check", command=command,
        **inputs,
    )


def _init_repo(tmp_path: Path, monkeypatch, *, branch: str = "worker") -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", branch)
    return repo


def test_sparse_exclusion_allows_oversized_excluded_history(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path, monkeypatch, branch="task-V-42/worker")
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "feature.py").write_text("value = 1\n")
    (repo / "artifacts/V-1").mkdir(parents=True)
    (repo / "artifacts/V-1/big.bin").write_bytes(b"A" * (48 * 1024))
    (repo / ".orchestra/tasks/V-2").mkdir(parents=True)
    (repo / ".orchestra/tasks/V-2/archive.bin").write_bytes(b"B" * (48 * 1024))
    base = commit(repo)

    (repo / "feature.py").write_text("value = 2\n")
    (repo / TEST).write_text(
        "from feature import value\n"
        "from pathlib import Path\n\n"
        "def test_feature():\n"
        "    assert not Path('artifacts/V-1/big.bin').exists()\n"
        "    assert not Path('.orchestra/tasks/V-2/archive.bin').exists()\n"
        "    assert value == 2\n"
    )
    head = commit(repo)
    contract = _make_contract(repo, base, [TEST], f".venv/bin/pytest -q {TEST}")

    monkeypatch.setattr(oracle, "_MAX_TREE_BYTES", 64 * 1024)
    result = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert result["status"] == "passed"
    assert result["evidence"] == "red_green"
    assert result["candidate_status"] == "passed"
    assert result["base_status"] == "failed"

    # Without sparse exclusion, the same oversized repo must still fail closed.
    monkeypatch.setattr(oracle, "_sparse_rule", lambda _repo: None)
    rejected = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert rejected["status"] == "inconclusive"
    assert rejected["reason"] == "snapshot_failed"


def test_sparse_keeps_pinned_changed_own_and_included_paths(tmp_path, monkeypatch):
    from app.sparse_worktree import Rule

    repo = _init_repo(tmp_path, monkeypatch, branch="task-V-777/worker")
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "artifacts/V-1").mkdir(parents=True)
    (repo / "artifacts/V-1/huge.bin").write_bytes(b"X" * (80 * 1024))
    # Own task directories (both exact and glob suffix)
    (repo / ".orchestra/tasks/V-777").mkdir(parents=True)
    (repo / ".orchestra/tasks/V-777/spec.txt").write_text("own-task\n")
    (repo / "artifacts/V-777-extra").mkdir(parents=True)
    (repo / "artifacts/V-777-extra/meta.txt").write_text("own-glob\n")
    # Explicitly included directory under excluded prefix
    (repo / "artifacts/shared").mkdir(parents=True)
    (repo / "artifacts/shared/lib.txt").write_text("shared-lib\n")
    # Changed path under another task's excluded prefix
    (repo / ".orchestra/tasks/V-50").mkdir(parents=True)
    (repo / ".orchestra/tasks/V-50/data.txt").write_text("old\n")
    # Pinned test under an excluded prefix
    (repo / "artifacts/pinned").mkdir(parents=True)
    pinned_test = "artifacts/pinned/test_sparse_keep.py"
    (repo / pinned_test).write_text(
        "from pathlib import Path\n\n"
        "def test_sparse_keep():\n"
        "    assert not Path('artifacts/V-1/huge.bin').exists()\n"
        "    assert Path('.orchestra/tasks/V-777/spec.txt').read_text().strip() == 'own-task'\n"
        "    assert Path('artifacts/V-777-extra/meta.txt').read_text().strip() == 'own-glob'\n"
        "    assert Path('artifacts/shared/lib.txt').read_text().strip() == 'shared-lib'\n"
        "    assert Path('.orchestra/tasks/V-50/data.txt').read_text().strip() == 'new'\n"
    )
    base = commit(repo)

    (repo / ".orchestra/tasks/V-50/data.txt").write_text("new\n")
    head = commit(repo)
    contract = _make_contract(repo, base, [pinned_test], f".venv/bin/pytest -q {pinned_test}")

    rule = Rule(
        exclude=["artifacts/", ".orchestra/tasks/"],
        include=["artifacts/shared/"],
        own=[".orchestra/tasks/{id}", "artifacts/{id}-*"],
    )
    monkeypatch.setattr(oracle, "_sparse_rule", lambda _repo: rule)
    monkeypatch.setattr(oracle, "_MAX_TREE_BYTES", 64 * 1024)

    result = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert result["status"] == "passed"
    assert result["evidence"] == "red_green"
    assert result["provenance"] == "pinned"


def test_relative_parent_file_and_sparse_target_symlinks(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path, monkeypatch, branch="task-V-88/worker")
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "subdir").mkdir()
    (repo / "subdir/helper.py").write_text("VALUE = 1\n")
    (repo / ".orchestra/tasks/V-725/runtime").mkdir(parents=True)
    (repo / ".orchestra/tasks/V-725/runtime/helper.py").write_text("TAG = 'from-excluded'\n")
    (repo / ".orchestra/tasks/V-725/runtime/huge.bin").write_bytes(b"Z" * (80 * 1024))
    (repo / "tools").mkdir()
    (repo / "tools/helper.py").symlink_to("../subdir/helper.py")
    (repo / "tools/sparse_helper.py").symlink_to("../.orchestra/tasks/V-725/runtime/helper.py")
    base = commit(repo)

    (repo / "subdir/helper.py").write_text("VALUE = 2\n")
    (repo / TEST).write_text(
        "from pathlib import Path\n"
        "import importlib.util\n\n"
        "def _load(path):\n"
        "    spec = importlib.util.spec_from_file_location('mod', path)\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(mod)\n"
        "    return mod\n\n"
        "def test_feature():\n"
        "    assert Path('tools/helper.py').is_symlink()\n"
        "    assert Path('tools/sparse_helper.py').is_symlink()\n"
        "    assert not Path('.orchestra/tasks/V-725/runtime/huge.bin').exists()\n"
        "    assert _load('tools/sparse_helper.py').TAG == 'from-excluded'\n"
        "    assert _load('tools/helper.py').VALUE == 2\n"
    )
    head = commit(repo)
    contract = _make_contract(repo, base, [TEST], f".venv/bin/pytest -q {TEST}")

    monkeypatch.setattr(oracle, "_MAX_TREE_BYTES", 64 * 1024)
    result = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert result["status"] == "passed"
    assert result["evidence"] == "red_green"


def test_sparse_symlink_target_still_enforces_max_tree_bytes(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path, monkeypatch, branch="task-V-89/worker")
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / ".orchestra/tasks/V-725/runtime").mkdir(parents=True)
    (repo / ".orchestra/tasks/V-725/runtime/huge.bin").write_bytes(b"Z" * (80 * 1024))
    (repo / "tools").mkdir()
    (repo / "tools/big_link.bin").symlink_to("../.orchestra/tasks/V-725/runtime/huge.bin")
    base = commit(repo)

    (repo / TEST).write_text("def test_feature(): assert True\n")
    head = commit(repo)
    contract = _make_contract(repo, base, [TEST], f".venv/bin/pytest -q {TEST}")

    monkeypatch.setattr(oracle, "_MAX_TREE_BYTES", 64 * 1024)
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    result = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "snapshot_failed"


def test_relative_parent_directory_symlink_is_exported(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path, monkeypatch)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / ".claude/skills/my-skill").mkdir(parents=True)
    (repo / ".claude/skills/my-skill/SKILL.md").write_text("v1\n")
    (repo / ".codex/skills").mkdir(parents=True)
    (repo / ".codex/skills/my-skill").symlink_to("../../.claude/skills/my-skill")
    base = commit(repo)

    (repo / ".claude/skills/my-skill/SKILL.md").write_text("v2\n")
    (repo / TEST).write_text(
        "from pathlib import Path\n\n"
        "def test_feature():\n"
        "    link = Path('.codex/skills/my-skill')\n"
        "    assert link.is_symlink() and link.is_dir()\n"
        "    assert (link / 'SKILL.md').read_text().strip() == 'v2'\n"
    )
    head = commit(repo)
    contract = _make_contract(repo, base, [TEST], f".venv/bin/pytest -q {TEST}")

    result = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert result["status"] == "passed"
    assert result["evidence"] == "red_green"


@pytest.mark.parametrize(("link_path", "target"), [
    ("a/escape", "../../etc/passwd"),
    ("a/mid_escape", "../../candidate/feature.py"),
    ("abs_link", "/etc/passwd"),
    ("a/git_link", "../.git/config"),
    ("a/venv_link", "../.venv/bin/python"),
    ("a/root_link", ".."),
    ("a/dangling", "../does_not_exist.py"),
    ("a/trailing_file", "../feature.py/"),
])
def test_unsafe_symlinks_fail_closed(create, monkeypatch, link_path, target):
    request = create()
    repo = Path(request["worktree_path"])
    full = repo / link_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.symlink_to(target)
    request["worker_head"] = commit(repo)
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    result = oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "snapshot_failed"


def test_symlink_to_symlink_and_chain_escape_fail_closed(create, monkeypatch):
    # Direct symlink-to-symlink must fail closed.
    request = create()
    repo = Path(request["worktree_path"])
    (repo / "a").mkdir()
    (repo / "b").mkdir()
    (repo / "a/link1").symlink_to("../feature.py")
    (repo / "b/link2").symlink_to("../a/link1")
    request["worker_head"] = commit(repo)
    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    result = oracle.evaluate_candidate(**request)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "snapshot_failed"


def test_symlink_chain_traversal_escape_fails_closed(tmp_path, monkeypatch):
    # Lexical normpath of a/b/c/escape -> dirlink/../../../etc/passwd would land on tracked
    # a/etc/passwd, while OS resolution follows a/b/c/dirlink -> x and escapes the export root.
    repo = _init_repo(tmp_path, monkeypatch)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "x").mkdir()
    (repo / "x/dummy.txt").write_text("ok\n")
    (repo / "a/etc").mkdir(parents=True)
    (repo / "a/etc/passwd").write_text("decoy\n")
    (repo / "a/b/c").mkdir(parents=True)
    (repo / "a/b/c/dirlink").symlink_to("../../../x")
    base = commit(repo)

    (repo / "a/b/c/escape").symlink_to("dirlink/../../../etc/passwd")
    (repo / TEST).write_text("def test_feature(): assert True\n")
    head = commit(repo)
    contract = _make_contract(repo, base, [TEST], f".venv/bin/pytest -q {TEST}")

    monkeypatch.setattr(oracle.runner, "run_command", lambda *a, **k: pytest.fail("ran"))
    result = oracle.evaluate_candidate(acceptance=contract, worktree_path=str(repo), worker_head=head)
    assert result["status"] == "inconclusive"
    assert result["reason"] == "snapshot_failed"

    # Also verify _export enforces the same invariant directly.
    tree = {
        "x/dummy.txt": ("100644", git(repo, "rev-parse", f"{head}:x/dummy.txt")),
        "a/etc/passwd": ("100644", git(repo, "rev-parse", f"{head}:a/etc/passwd")),
        "a/b/c/dirlink": ("120000", git(repo, "rev-parse", f"{head}:a/b/c/dirlink")),
        "a/b/c/escape": ("120000", git(repo, "rev-parse", f"{head}:a/b/c/escape")),
    }
    dest = tmp_path / "direct-export"
    dest.mkdir()
    with pytest.raises(oracle._Refusal, match="snapshot_failed"):
        oracle._export(str(repo), tree, dest)


def _run_goal_pytest_export(tmp_path: Path, code: str, *, test_name: str = "test_sub.py"):
    import shlex
    import sys
    from app import goal_pytest

    root = tmp_path / "candidate"
    root.mkdir()
    (root / test_name).write_text(code)
    cmd = shlex.join([sys.executable, "-I", "-B", "-S", goal_pytest.__file__, "-q", test_name])
    res = oracle.runner.run_command(cmd, str(root), timeout=15)
    report = goal_pytest.read_report(root, res["exit_code"])
    return res, report


def test_unittest_subtests_red_green_in_evaluate_candidate(create):
    subtest_code = """import unittest
from feature import value

class FeatureTest(unittest.TestCase):
    def test_values(self):
        for expected in (2, 2):
            with self.subTest(expected=expected):
                self.assertEqual(value, expected)
"""
    request = create(existing=True, base="value = 1", new="value = 2", test=subtest_code)
    result = oracle.evaluate_candidate(**request)
    assert result == {
        "worker_head": request["worker_head"], "base_sha": request["acceptance"]["base_sha"],
        "status": "passed", "reason": "", "provenance": "pinned",
        "candidate_status": "passed", "base_status": "failed", "exit_code": 0,
        "base_exit_code": 1, "evidence": "red_green",
    }


@pytest.mark.parametrize(("code", "node", "expected_exit", "expected_passed", "expected_failed"), [
    (
        """import unittest
class T(unittest.TestCase):
    def test_mix(self):
        with self.subTest(i=1):
            self.assertEqual(1, 2)
        with self.subTest(i=2):
            self.assertEqual(2, 2)
""",
        "test_sub.py::T::test_mix", 1, set(), {"test_sub.py::T::test_mix"},
    ),
    (
        """import unittest
class T(unittest.TestCase):
    def test_skip(self):
        with self.subTest(i=1):
            self.skipTest("ignored")
        with self.subTest(i=2):
            self.assertTrue(True)
""",
        "test_sub.py::T::test_skip", 0, {"test_sub.py::T::test_skip"}, set(),
    ),
    (
        """def test_native_mix(subtests):
    with subtests.test(i=1):
        assert 1 == 2
    with subtests.test(i=2):
        assert 2 == 2
""",
        "test_sub.py::test_native_mix", 1, set(), {"test_sub.py::test_native_mix"},
    ),
    (
        """import pytest
def test_native_skip_xfail(subtests):
    with subtests.test(i=1):
        pytest.skip("ignored")
    with subtests.test(i=2):
        pytest.xfail("expected")
    with subtests.test(i=3):
        assert True
""",
        "test_sub.py::test_native_skip_xfail", 0, {"test_sub.py::test_native_skip_xfail"}, set(),
    ),
    (
        """import unittest
class T(unittest.TestCase):
    def test_all_fail(self):
        for i in (1, 2):
            with self.subTest(i=i):
                self.assertEqual(i, 99)
""",
        "test_sub.py::T::test_all_fail", 1, set(), {"test_sub.py::T::test_all_fail"},
    ),
    (
        """import unittest
class T(unittest.TestCase):
    def test_parent_fail(self):
        with self.subTest(i=1):
            self.assertTrue(True)
        raise RuntimeError("boom")
""",
        "test_sub.py::T::test_parent_fail", 1, set(), {"test_sub.py::T::test_parent_fail"},
    ),
])
def test_goal_pytest_subtest_outcomes(tmp_path, code, node, expected_exit, expected_passed, expected_failed):
    res, report = _run_goal_pytest_export(tmp_path, code)
    assert res["exit_code"] == expected_exit, res["output"]
    assert report is not None
    assert report["PASSED"] == expected_passed
    assert report["FAILED"] == expected_failed
    assert node in (report["PASSED"] | report["FAILED"])


def test_goal_pytest_rejects_malformed_and_out_of_phase_subtests(tmp_path):
    import io
    import json
    from app import goal_pytest

    root = tmp_path.resolve()
    node = "test_a.py::test_one"
    base = dict(nodeid=node, fspath="test_a.py", xfail=False)

    def parse(rows, *, code=0, failed=0, collected=1):
        summary = dict(records=len(rows), exit_code=code, collected=collected,
                       failed=failed, stopped=False, root=str(root))
        payload = "".join(json.dumps(r) + "\n" for r in [*rows, summary])
        return goal_pytest._read(io.StringIO(payload), root, code)

    # Legacy rows without the "subtest" field remain accepted.
    legacy = parse([
        {**base, "when": "setup", "outcome": "passed"},
        {**base, "when": "call", "outcome": "passed"},
        {**base, "when": "teardown", "outcome": "passed"},
    ])
    assert legacy == {"PASSED": {node}, "FAILED": set(), "collection": set()}

    bad_cases = [
        # Non-bool subtest values
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed", "subtest": 1},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed", "subtest": "true"},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed", "subtest": None},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        # subtest=True outside "call" phase
        ([{**base, "when": "collect", "outcome": "passed", "subtest": True},
          {**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        ([{**base, "when": "setup", "outcome": "passed", "subtest": True},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed", "subtest": True}], 0, 0),
        # subtest=True before setup
        ([{**base, "when": "call", "outcome": "passed", "subtest": True},
          {**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        # subtest=True after parent call (during teardown phase)
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed", "subtest": True},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        # subtest=True after teardown
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed", "subtest": True}], 0, 0),
        # Missing closing parent call
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "passed", "subtest": True},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        # Failing subtest claiming exit_code=0 or failed=0
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "failed", "subtest": True},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 0, 0),
        ([{**base, "when": "setup", "outcome": "passed"},
          {**base, "when": "call", "outcome": "failed", "subtest": True},
          {**base, "when": "call", "outcome": "passed"},
          {**base, "when": "teardown", "outcome": "passed"}], 1, 0),
    ]
    for rows, code, failed in bad_cases:
        assert parse(rows, code=code, failed=failed) is None
