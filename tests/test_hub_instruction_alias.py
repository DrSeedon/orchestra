"""Offline contracts for root instruction aliases in Hub worker copies."""

import hashlib
import tarfile
from pathlib import Path

import pytest

from app import hub_workspace as hw
from tests.test_hub_workspace import _backend, _git, repo  # noqa: F401


PAIRS = [("CLAUDE.md", "AGENTS.md"), ("AGENTS.md", "CLAUDE.md")]


def _instructions(repo, alias, source):
    (repo / source).write_bytes(b"first\n")
    (repo / alias).symlink_to(source)
    _git(repo, "add", alias, source)
    _git(repo, "commit", "-qm", "root instructions")


def _worker(repo, tmp_path, monkeypatch):
    backend, ssh, mc = _backend(repo, tmp_path, monkeypatch, lambda _: None)
    ws_id = hw.WorkspaceState.new_id()
    state = hw.WorkspaceState(ws_id, str(repo), str(ssh.base / ws_id))
    return backend, ssh, mc, state


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,source", PAIRS)
@pytest.mark.parametrize("paths", [None, ["src"]])
async def test_worker_archives_and_deltas(repo, tmp_path, monkeypatch, alias, source, paths):
    _instructions(repo, alias, source)
    backend, ssh, mc, state = _worker(repo, tmp_path, monkeypatch)
    options = hw.ProjectOptions()
    for fresh, data in [(True, b"first\n"), (False, b"second\n")]:
        (repo / source).write_bytes(data)
        plan = hw.plan_upload(repo, paths, known=[])
        await backend._provision(mc, ssh, repo, state, plan, options, fresh, tmp_path)
        with tarfile.open(tmp_path / "in.tar") as archive:
            assert {alias, source} <= set(archive.getnames())
            if not fresh:
                assert sorted(archive.getnames()) == sorted([alias, source])
            for name in (alias, source):
                member = archive.getmember(name)
                assert member.type == tarfile.REGTYPE
                assert archive.extractfile(member).read() == data
                assert state.manifest[name] == hashlib.sha256(data).hexdigest()
                assert (Path(state.remote_dir) / name).read_bytes() == data
        assert state.manifest == plan.manifest
        assert hw.local_delta(repo, plan, state.manifest) == ([], [])
        assert (repo / alias).readlink() == Path(source)


def _archive(repo, tmp_path, plan):
    path = tmp_path / "bundle.tar"
    hw.write_tar(repo, sorted(plan.manifest), path, known=[], plan=plan)
    with tarfile.open(path) as archive:
        assert all(m.type == tarfile.REGTYPE for m in archive)
        return {name: archive.extractfile(name).read() for name in archive.getnames()}


def test_two_regular_files_remain_independent(repo, tmp_path):
    for name in PAIRS[0]:
        (repo / name).write_text(name)
    plan = hw.plan_upload(repo, ["src"], known=[])
    contents = _archive(repo, tmp_path, plan)
    assert all(contents[name] == name.encode() for name in PAIRS[0])
    (repo / "AGENTS.md").write_text("revised")
    updated = hw.plan_upload(repo, ["src"], known=[])
    assert hw.local_delta(repo, updated, plan.manifest) == (["AGENTS.md"], [])
    (repo / "CLAUDE.md").unlink()
    (repo / "CLAUDE.md").symlink_to("AGENTS.md")
    with pytest.raises(hw.HubWorkspaceError):
        _archive(repo, tmp_path, updated)


@pytest.mark.parametrize("target", [
    "README.md", "sub/AGENTS.md", "src/../AGENTS.md", "../AGENTS.md", "absolute",
    "link/AGENTS.md", ".git/config", "secrets.json", "CLAUDE.md", "cycle", "chain", "missing",
])
def test_no_other_symlink_is_materialized(repo, tmp_path, target):
    (repo / "sub").mkdir()
    (repo / "link").symlink_to("sub")
    (repo / "sub/AGENTS.md").write_text("out of scope")
    (tmp_path / "AGENTS.md").write_text("outside")
    (repo / "README.md").write_text("different file")
    (repo / "secrets.json").write_text("blocked name")
    (repo / "src/CLAUDE.md").symlink_to("AGENTS.md")
    (repo / "src/AGENTS.md").write_text("nested")
    (repo / "another").symlink_to("AGENTS.md")
    if target in {"cycle", "chain"}:
        (repo / "AGENTS.md").symlink_to("CLAUDE.md" if target == "cycle" else "README.md")
        target = "AGENTS.md"
    elif target == "missing":
        target = "AGENTS.md"
    else:
        (repo / "AGENTS.md").write_text("ok")
        if target == "absolute":
            target = str(repo / "AGENTS.md")
    (repo / "CLAUDE.md").symlink_to(target)
    plan = hw.plan_upload(repo, ["src"], known=[])
    contents = _archive(repo, tmp_path, plan)
    assert {"CLAUDE.md", "src/CLAUDE.md", "another", "sub/AGENTS.md", "secrets.json"}.isdisjoint(contents)
    assert (repo / "CLAUDE.md").is_symlink()


@pytest.mark.parametrize("ignored", ["AGENTS.md", "CLAUDE.md"])
def test_git_exclusion_applies_at_plan_and_transfer(repo, tmp_path, ignored):
    (repo / "AGENTS.md").write_text("ok")
    (repo / "CLAUDE.md").symlink_to("./AGENTS.md")
    plan = hw.plan_upload(repo, known=[])
    assert _archive(repo, tmp_path, plan)["CLAUDE.md"] == b"ok"
    (repo / ".gitignore").write_text(f"/{ignored}\n")
    with pytest.raises(hw.HubWorkspaceError):
        _archive(repo, tmp_path, plan)
    assert "CLAUDE.md" not in hw.plan_upload(repo, known=[]).manifest


def test_sparse_missing_source_is_not_fetched(repo):
    _instructions(repo, *PAIRS[0])
    _git(repo, "sparse-checkout", "init", "--no-cone")
    _git(repo, "sparse-checkout", "set", "/src/", "/CLAUDE.md")
    plan = hw.plan_upload(repo, ["src"], known=[])
    assert set(plan.manifest) == {"src/keep.txt"}
    assert (repo / "CLAUDE.md").is_symlink() and not (repo / "AGENTS.md").exists()
    assert not plan.materialized


@pytest.mark.parametrize("alias,source", PAIRS)
def test_credential_and_size_checks_charge_both_names(repo, alias, source):
    _instructions(repo, alias, source)
    plan = hw.plan_upload(repo, known=[])
    size = sum((repo / name).stat().st_size for name in plan.manifest)
    assert plan.total_bytes == size
    for limit in [hw.ProjectOptions(max_total_bytes=size - 1),
                  hw.ProjectOptions(max_files=len(plan.manifest) - 1)]:
        with pytest.raises(hw.HubWorkspaceError, match="too large"):
            hw.plan_upload(repo, known=[], options=limit)
    small = hw.plan_upload(repo, known=[], options=hw.ProjectOptions(max_file_bytes=5))
    assert {alias, source}.isdisjoint(small.manifest)
    for payload in [b"private literal", b"\0private literal", b"ghp_" + b"x" * 36]:
        (repo / source).write_bytes(payload)
        assert {alias, source}.isdisjoint(hw.plan_upload(repo, known=["private literal"]).manifest)


@pytest.mark.asyncio
@pytest.mark.parametrize("swap", ["link", "regular", "same-bytes", "rewrite", "larger", "source-link", "during"])
async def test_swap_aborts_before_put(repo, tmp_path, monkeypatch, swap):
    alias, source = PAIRS[0]
    _instructions(repo, alias, source)
    backend, ssh, mc, state = _worker(repo, tmp_path, monkeypatch)
    plan = hw.plan_upload(repo, ["src"], known=[])
    if swap == "during":
        original = tarfile.TarFile.addfile

        def swap_after_add(archive, member, *args, **kwargs):
            original(archive, member, *args, **kwargs)
            if member.name == alias:
                (repo / alias).unlink()
                (repo / alias).symlink_to("calc.py")

        monkeypatch.setattr(tarfile.TarFile, "addfile", swap_after_add)
    elif swap in {"link", "regular"}:
        (repo / alias).unlink()
        if swap == "link":
            (repo / alias).symlink_to("calc.py")
        else:
            (repo / alias).write_bytes(b"first\n")
    elif swap == "source-link":
        (repo / source).rename(tmp_path / source)
        (repo / source).symlink_to(tmp_path / source)
    elif swap == "same-bytes":
        (tmp_path / source).write_bytes(b"first\n")
        (tmp_path / source).replace(repo / source)
    else:
        (repo / source).write_bytes(b"other\n" if swap == "rewrite" else b"x" * 100)
    with pytest.raises(hw.HubWorkspaceError):
        await backend._provision(mc, ssh, repo, state, plan, hw.ProjectOptions(), True, tmp_path)
    assert not state.uploaded and not state.manifest and not Path(state.remote_dir).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,source", PAIRS)
@pytest.mark.parametrize("action", ["edit", "delete", "canonical"])
async def test_sync_back_preserves_link_and_refreshes_copy(repo, tmp_path, monkeypatch, alias, source, action):
    _instructions(repo, alias, source)
    before = (repo / alias).lstat()
    backend, ssh, mc, state = _worker(repo, tmp_path, monkeypatch)
    options = hw.ProjectOptions(persistent=True)
    backend._scope = str(repo)
    plan = hw.plan_upload(repo, known=[])
    await backend._provision(mc, ssh, repo, state, plan, options, True, tmp_path)
    remote = Path(state.remote_dir)
    assert (remote / alias).read_bytes() == b"first\n" and not (remote / alias).is_symlink()
    if action == "edit":
        (remote / alias).write_text("rejected")
    elif action == "delete":
        (remote / alias).unlink()
    else:
        (remote / source).write_bytes(b"second\n")
    report = await backend._sync_back(ssh, state, repo, tmp_path)
    assert "NOT COMMITTED" not in report
    assert ("rejected" in report) == (action != "canonical")
    assert alias not in state.hub_made
    assert (repo / alias).readlink() == Path(source)
    assert (repo / alias).lstat().st_ino == before.st_ino
    expected = b"second\n" if action == "canonical" else b"first\n"
    assert (repo / source).read_bytes() == expected
    assert not _git(repo, "status", "--porcelain")
    next_plan = hw.plan_upload(repo, known=[])
    assert hw.local_delta(repo, next_plan, state.manifest) == ([alias], [])
    if action == "edit":
        (remote / alias).write_text("later WIP")
        with pytest.raises(hw.HubWorkspaceError, match="WIP conflict"):
            await backend._provision(mc, ssh, repo, state, next_plan, options, False, tmp_path)
        (remote / alias).write_text("rejected")
    await backend._provision(mc, ssh, repo, state, next_plan, options, False, tmp_path)
    assert state.manifest == next_plan.manifest
    assert (remote / alias).read_bytes() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,source", PAIRS)
async def test_retained_copy_gains_only_missing_alias(repo, tmp_path, monkeypatch, alias, source):
    _instructions(repo, alias, source)
    backend, ssh, mc, state = _worker(repo, tmp_path, monkeypatch)
    options = hw.ProjectOptions()
    plan = hw.plan_upload(repo, ["src"], known=[])
    # The old broker transferred only the regular source.
    state.manifest = {name: digest for name, digest in plan.manifest.items() if name != alias}
    old_tar = tmp_path / "old.tar"
    hw.write_tar(repo, sorted(state.manifest), old_tar, known=[])
    await ssh.put(state.remote_dir, old_tar)
    state.uploaded = True
    assert hw.local_delta(repo, plan, state.manifest) == ([alias], [])
    await backend._provision(mc, ssh, repo, state, plan, options, False, tmp_path)
    with tarfile.open(tmp_path / "in.tar") as archive:
        assert archive.getnames() == [alias]
        assert archive.getmember(alias).type == tarfile.REGTYPE
        assert archive.extractfile(alias).read() == (repo / source).read_bytes()
    (repo / alias).unlink()
    (repo / alias).symlink_to("calc.py")
    updated = hw.plan_upload(repo, ["src"], known=[])
    assert hw.local_delta(repo, updated, state.manifest) == ([], [alias])
    await backend._provision(mc, ssh, repo, state, updated, options, False, tmp_path)
    assert not (Path(state.remote_dir) / alias).exists()
    assert (repo / alias).readlink() == Path("calc.py")


def test_actual_alias_bytes_are_rescanned_and_unplanned_links_refused(repo, tmp_path):
    alias, source = PAIRS[0]
    _instructions(repo, alias, source)
    plan = hw.plan_upload(repo, known=[])
    with pytest.raises(hw.HubWorkspaceError, match="credential"):
        hw.write_tar(repo, [alias], tmp_path / "secret.tar", known=["first"], plan=plan)
    with pytest.raises(hw.HubWorkspaceError):
        hw.write_tar(repo, [alias], tmp_path / "unplanned.tar", known=[])


def test_parent_swap_cannot_redirect_a_planned_read(repo, tmp_path):
    plan = hw.plan_upload(repo, known=[])
    (repo / "src").rename(tmp_path / "outside")
    (repo / "src").symlink_to(tmp_path / "outside")
    with pytest.raises(hw.HubWorkspaceError):
        _archive(repo, tmp_path, plan)
