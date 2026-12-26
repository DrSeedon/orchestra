import io
import tarfile

import pytest


def _write_archive(path, *members):
    with tarfile.open(path, "w") as archive:
        for member in members:
            if member.isreg():
                contents = b"snapshot\n"
                member.size = len(contents)
                archive.addfile(member, io.BytesIO(contents))
            else:
                archive.addfile(member)


def _symlink(name, target):
    member = tarfile.TarInfo(name)
    member.type = tarfile.SYMTYPE
    member.linkname = target
    return member


def test_target_archive_omits_external_links_and_keeps_internal_links(tmp_path):
    from app import merge_test_gate as gate

    tree = tmp_path / "tree"
    tree.mkdir()
    archive = tmp_path / "target.tar"
    _write_archive(
        archive,
        _symlink("links/old_abs", "/nonexistent/abs/target"),
        _symlink("links/old_relative", "../../outside"),
        _symlink("links/internal", "../source/value"),
        tarfile.TarInfo("source/value"),
    )

    gate._extract_target_archive(archive, tree)

    assert not (tree / "links" / "old_abs").is_symlink()
    assert not (tree / "links" / "old_relative").is_symlink()
    assert (tree / "links" / "internal").is_symlink()
    assert (tree / "links" / "internal").read_text() == "snapshot\n"


@pytest.mark.parametrize("name", ["../escape", "nested/../escape", "/escape"])
def test_target_archive_rejects_non_relative_member_paths(tmp_path, name):
    from app import merge_test_gate as gate

    tree = tmp_path / "tree"
    tree.mkdir()
    archive = tmp_path / "target.tar"
    _write_archive(archive, tarfile.TarInfo(name))

    with pytest.raises(tarfile.FilterError, match="invalid snapshot path"):
        gate._extract_target_archive(archive, tree)

    assert not list(tree.iterdir())
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("link_type", ["absolute", "escaping_relative", "internal"])
def test_target_archive_rejects_regular_file_through_symlink(tmp_path, link_type):
    from app import merge_test_gate as gate

    tree = tmp_path / "tree"
    inside = tree / "inside"
    inside.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link_target = {
        "absolute": str(outside),
        "escaping_relative": "../outside",
        "internal": "inside",
    }[link_type]
    archive = tmp_path / "target.tar"
    _write_archive(
        archive,
        _symlink("link", link_target),
        tarfile.TarInfo("link/payload"),
    )

    with pytest.raises(tarfile.FilterError, match="snapshot path crosses a symlink"):
        gate._extract_target_archive(archive, tree)

    assert not (outside / "payload").exists()
    assert not (inside / "payload").exists()
    assert not (tree / "link" / "payload").exists()


def test_mutation_overlay_rejects_new_external_link(tmp_path):
    from app import merge_test_gate as gate

    worker = tmp_path / "worker"
    worker.mkdir()
    (worker / "new_link").symlink_to("/nonexistent/abs/target")
    tree = tmp_path / "tree"
    tree.mkdir()

    with pytest.raises(tarfile.AbsoluteLinkError):
        gate._copy_artifact_into_tree(worker, tree, "new_link")

    assert not (tree / "new_link").is_symlink()


def test_mutation_overlay_refuses_to_write_through_symlink(tmp_path):
    from app import merge_test_gate as gate

    worker = tmp_path / "worker"
    (worker / "link").mkdir(parents=True)
    (worker / "link" / "payload").write_text("worker content\n")
    tree = tmp_path / "tree"
    tree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (tree / "link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(tarfile.FilterError, match="snapshot path crosses a symlink"):
        gate._copy_artifact_into_tree(worker, tree, "link/payload")

    assert not (outside / "payload").exists()


def test_mutation_paths_keep_dot_directories_and_drop_deleted_tests(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from app import merge_test_gate as gate
    from tests.test_merge_test_gate import _mutation_repo

    repo, target = _mutation_repo(
        tmp_path,
        "from app.widget import VALUE\n\n"
        "def test_widget():\n    assert VALUE == 2\n",
    )
    observed = []
    monkeypatch.setattr(
        gate, "changed_paths",
        lambda *_args, **_kwargs: [
            "app/widget.py", "tests/test_widget.py", "tests/test_deleted.py",
            ".orchestra/tasks/V-702/helper.py",
        ],
    )
    monkeypatch.setattr(
        gate, "changed_test_nodes",
        lambda *_args: (["tests/test_widget.py::test_widget"], []),
    )

    original_tree = gate._mutation_tree

    @contextmanager
    def track_tree(worktree, target_sha, tests, *, source_artifacts=None):
        observed.append((list(tests), list(source_artifacts or [])))
        with original_tree(
            worktree, target_sha, tests, source_artifacts=source_artifacts,
        ) as tree:
            yield tree

    monkeypatch.setattr(gate, "_mutation_tree", track_tree)
    monkeypatch.setattr(
        gate, "run_pytest",
        lambda _worktree, tests, **_kwargs: {
            "status": gate.PASSED, "reason": "", "exit_code": 0,
            "output": "passed", "tests": list(tests),
        },
    )
    result = gate.evaluate_test_gate(str(repo), target_ref="main", target_sha=target)

    assert result["changed_tests"] == ["tests/test_deleted.py", "tests/test_widget.py"]
    assert result["changed_sources"] == ["app/widget.py"]
    assert observed == [
        (["tests/test_deleted.py", "tests/test_widget.py"], ["app/widget.py"]),
        (["tests/test_deleted.py", "tests/test_widget.py"], []),
    ]
    assert result["mutation_gate"]["status"] == gate.FAILED
    assert result["mutation_gate"]["reason"] == "tests_not_guarding_source"


def test_pytest_usage_error_is_not_a_test_failure(monkeypatch, tmp_path):
    import subprocess

    from app import merge_test_gate as gate

    def usage_error(argv, **_kwargs):
        return subprocess.CompletedProcess(
            argv, gate.USAGE_ERROR_EXIT_CODE, "ERROR: usage: pytest [options]", "",
        )

    monkeypatch.setattr(gate.subprocess, "run", usage_error)

    result = gate.run_pytest(str(tmp_path), ["tests/test_widget.py"])

    assert result["status"] == gate.INCONCLUSIVE
    assert result["reason"] == "pytest_usage_error"
    assert result["exit_code"] == gate.USAGE_ERROR_EXIT_CODE


def _collection_repo(tmp_path, healthy_assertion=None):
    from tests.test_merge_test_gate import _git, _mutation_repo

    repo, target = _mutation_repo(tmp_path, "def test_original():\n    assert True\n")
    (repo / "app/widget.py").write_text("VALUE = 2\nNEW = True\n")
    (repo / "tests/test_broken.py").write_text(
        "from app.widget import NEW\n\ndef test_new():\n    assert True\n"
    )
    if healthy_assertion:
        (repo / "tests/test_widget.py").write_text(
            "from app.widget import VALUE\n\ndef test_value():\n    assert " + healthy_assertion + "\n"
        )
    else:
        (repo / "tests/test_widget.py").write_text("def test_original():\n    assert True\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add worker symbol and tests")
    return repo, target


@pytest.mark.parametrize("assertion, expected", [
    ("VALUE == 2", "guarded_source_change"),
    (None, "red_at_collection"),
    ("VALUE > 0", "red_at_collection"),
])
def test_collection_error_is_advisory_and_only_healthy_failure_proves_change(
    tmp_path, assertion, expected,
):
    from app import merge_test_gate as gate

    repo, target = _collection_repo(tmp_path, assertion)
    result = gate.evaluate_test_gate(str(repo), target_sha=target)
    mutation = result["mutation_gate"]
    assert result["status"] == gate.PASSED
    assert mutation["control_status"] == gate.PASSED
    assert mutation["red_at_collection"] == ["tests/test_broken.py"]
    assert mutation["red_at_collection_nodes"] == ["tests/test_broken.py::test_new"]
    assert mutation["reason"] == expected
    healthy = "tests/test_widget.py::test_value"
    if expected == "guarded_source_change":
        assert mutation["status"] == gate.PASSED
        assert mutation["mutation_failed_tests"] == [healthy]
    else:
        assert mutation["status"] == gate.INCONCLUSIVE
        if assertion:
            assert mutation["passed_tests"] == [healthy]
        else:
            assert mutation["selected_nodes"] == mutation["red_at_collection_nodes"]


def test_real_cli_usage_error_does_not_retry(tmp_path, monkeypatch):
    from app import merge_test_gate as gate

    repo, target = _collection_repo(tmp_path, "VALUE == 2")
    original = gate.run_pytest
    calls = []

    def run(tree, nodes, **kwargs):
        calls.append(nodes)
        if len(calls) > 1:
            nodes = [*nodes, "--unknown-pytest-option"]
        return original(tree, nodes, **kwargs)

    monkeypatch.setattr(gate, "run_pytest", run)
    mutation = gate.evaluate_mutation_gate(
        str(repo), gate.changed_paths(str(repo), target_sha=target), target_sha=target,
    )
    assert mutation["control_status"] == gate.PASSED
    assert mutation["status"] == gate.INCONCLUSIVE
    assert mutation["reason"] == "pytest_usage_error"
    assert mutation["red_at_collection"] == []
    assert len(calls) == 2


def _usage(output):
    return {"status": "inconclusive", "reason": "pytest_usage_error", "output": output}


@pytest.mark.parametrize("status, reason, expected", [
    ("failed", "timeout_with_failures", "guarded_source_change"),
    ("inconclusive", "timeout", "timeout"),
    ("inconclusive", "os_error", "os_error"),
    ("skipped", "no_tests_after_deselect", "red_at_collection"),
])
def test_truncated_collection_diagnostic_and_retry_outcome(
    tmp_path, monkeypatch, status, reason, expected,
):
    from app import merge_test_gate as gate

    repo, target = _collection_repo(tmp_path, "VALUE == 2")
    healthy = "tests/test_widget.py::test_value"
    calls = []

    def run(tree, nodes, **kwargs):
        calls.append((tree, nodes))
        if len(calls) == 1:
            return {"status": gate.PASSED, "passed_tests": nodes}
        if len(calls) == 2:
            output = gate._diagnostic_output(
                "python", "ERROR collecting tests/test_broken.py\n" + "x" * 5000
                + f"\nERROR: found no collectors for {tree}/tests/test_broken.py::test_new\n"
                + f"ERROR: found no collectors for {tree}/other/{healthy}\n",
            )
            assert "ERROR collecting" not in output
            return _usage(output)
        assert tree == calls[1][0]
        assert nodes == [healthy]
        return {"status": status, "reason": reason, "failed_tests": [healthy] if status == gate.FAILED else []}

    monkeypatch.setattr(gate, "run_pytest", run)
    mutation = gate.evaluate_mutation_gate(
        str(repo), gate.changed_paths(str(repo), target_sha=target), target_sha=target,
    )
    assert len(calls) == 3
    assert mutation["red_at_collection"] == ["tests/test_broken.py"]
    assert mutation["reason"] == expected
    if status == gate.FAILED:
        assert mutation["status"] == gate.PASSED
        assert mutation["mutation_failed_tests"] == [healthy]
    else:
        assert mutation["status"] == gate.INCONCLUSIVE


@pytest.mark.parametrize("limit", ["success", "attempts", "deadline"])
def test_collection_retries_shrink_selection_and_share_budget(tmp_path, monkeypatch, limit):
    from app import merge_test_gate as gate

    nodes = [f"tests/test_{n}.py::test_value" for n in range(6)]
    calls = []
    clock = 0

    def run(tree, remaining, *, timeout, **kwargs):
        nonlocal clock
        calls.append(timeout)
        assert remaining == nodes[len(calls):]
        assert timeout == gate.MUTATION_MAX_TIMEOUT_SECONDS - clock
        clock += gate.MUTATION_MAX_TIMEOUT_SECONDS if limit == "deadline" else 1
        if limit == "success" and len(calls) == 2:
            return {"status": gate.PASSED, "passed_tests": remaining}
        return _usage(f"ERROR {remaining[0].partition('::')[0]}\nERROR tests/unrelated.py")

    monkeypatch.setattr(gate, "run_pytest", run)
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock)
    result = gate._retry_mutation_collection(
        tmp_path, nodes, _usage("____ ERROR collecting tests/test_0.py ____"),
        interpreter="python", exclude_orchestra_markers=True,
    )
    assert len(calls) == {"success": 2, "attempts": 3, "deadline": 1}[limit]
    assert result["status"] == gate.INCONCLUSIVE
    assert result["reason"] == "red_at_collection"
    assert result["red_at_collection_nodes"] == nodes[:4 if limit == "attempts" else 2]
    if limit == "success":
        assert result["passed_tests"] == nodes[2:]
