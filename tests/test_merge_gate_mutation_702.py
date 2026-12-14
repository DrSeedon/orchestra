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
