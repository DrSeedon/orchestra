import errno
import hashlib
import io
import os
import stat
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import hub_workspace as hw
from app.worktree_dirs import ensure_owner_tree


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive(path, files=(), directories=()):
    with tarfile.open(path, "w") as tar:
        for name, permissions in directories:
            info = tarfile.TarInfo(name)
            info.type, info.mode = tarfile.DIRTYPE, permissions
            tar.addfile(info)
        for name, data, permissions in files:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), permissions
            tar.addfile(info, io.BytesIO(data))
    return path


def test_owner_tree_repairs_only_directories_in_tree(tmp_path):
    root = tmp_path / "worktree"
    nested = root / "inner" / "restricted"
    nested.mkdir(parents=True)
    regular = nested / "data"
    regular.write_bytes(b"untouched")
    regular.chmod(0o400)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    (root / "link").symlink_to(outside, target_is_directory=True)
    nested.chmod(0o555)
    nested.parent.chmod(0o2644)
    root.chmod(0)

    ensure_owner_tree(root)
    ensure_owner_tree(root)

    assert mode(root) == 0o700
    assert mode(nested.parent) == 0o2744
    assert mode(nested) == 0o755
    assert mode(regular) == 0o400
    assert mode(outside) == 0o500
    assert (root / "link").is_symlink()


def test_owner_tree_refuses_symlink_root_and_ancestor(tmp_path):
    outside = tmp_path / "outside"
    child = outside / "child"
    child.mkdir(parents=True, mode=0o500)
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)

    for path in (link, link / "child"):
        with pytest.raises(OSError) as exc:
            ensure_owner_tree(path)
        assert exc.value.errno in {errno.ENOTDIR, errno.ELOOP}
    with pytest.raises(FileNotFoundError):
        ensure_owner_tree(tmp_path / "missing")
    assert mode(child) == 0o500


def test_import_preserves_conflict_and_repairs_only_used_parents(tmp_path):
    root = tmp_path / "worktree"
    existing = root / "a"
    existing.mkdir(parents=True)
    valuable = existing / "valuable"
    valuable.write_bytes(b"local edit")
    valuable.chmod(0o600)
    updated = existing / "updated"
    updated.write_bytes(b"baseline")
    updated.chmod(0o600)
    existing.chmod(0o644)
    unused = root / "unused"
    unused.mkdir(mode=0)
    snapshot = archive(tmp_path / "remote.tar", files=[
        ("a/valuable", b"remote edit", 0o644),
        ("a/updated", b"remote edit", 0o644),
        ("a/b/new", b"new", 0o755),
    ])

    previous = os.umask(0o177)
    try:
        result = hw.apply_changes(snapshot, root, {"a/valuable": digest(b"baseline"),
                                                  "a/updated": digest(b"baseline")}, known=[])
    finally:
        os.umask(previous)
        unused_mode = mode(unused)
        unused.chmod(0o700)

    assert result.conflicts == ["a/valuable"]
    assert result.changed == ["a/updated", "a/b/new"]
    assert valuable.read_bytes() == b"local edit"
    assert updated.read_bytes() == b"remote edit"
    assert mode(valuable) == mode(updated) == 0o600
    assert mode(existing) == 0o744
    assert mode(existing / "b") == 0o700
    assert mode(existing / "b/new") == 0o755
    assert unused_mode == 0


def test_import_refuses_internal_and_external_parent_links(tmp_path):
    root = tmp_path / "worktree"
    inside = root / "real"
    outside = tmp_path / "outside"
    inside.mkdir(parents=True)
    outside.mkdir()
    for kind, target in (("internal", inside), ("external", outside)):
        (root / kind).symlink_to(target, target_is_directory=True)
        (target / "kept").write_bytes(b"kept")
    snapshot = archive(tmp_path / "remote.tar", files=[
        ("internal/new", b"new", 0o644), ("external/new", b"new", 0o644),
    ])

    result = hw.apply_changes(snapshot, root, {"external/kept": digest(b"kept"),
                                              "internal/kept": digest(b"kept")}, known=[])

    assert not result.changed and not result.deleted
    assert {rel for rel, _ in result.rejected} == {
        "internal/new", "external/new", "internal/kept", "external/kept",
    }
    for target in (inside, outside):
        assert sorted(path.name for path in target.iterdir()) == ["kept"]
        assert (target / "kept").read_bytes() == b"kept"


@pytest.mark.parametrize("old,remote,expected", [
    (0o644, 0o755, 0o755), (0o755, 0o644, 0o644),
    (0o600, 0o755, 0o700), (0o700, 0o644, 0o600),
])
def test_import_updates_executable_without_widening_private_access(tmp_path, old, remote, expected):
    local = tmp_path / "worktree"
    local.mkdir()
    script = local / "script"
    script.write_bytes(b"old")
    script.chmod(old)
    snapshot = archive(tmp_path / "remote.tar", files=[("script", b"new", remote)])
    result = hw.apply_changes(snapshot, local, {"script": digest(b"old")}, known=[])
    assert result.changed == ["script"]
    assert script.read_bytes() == b"new"
    assert mode(script) == expected


@pytest.mark.asyncio
async def test_local_hub_upload_and_warm_copy_repair_directory_modes(tmp_path):
    root = tmp_path / "broker" / "workspaces"
    ssh = hw.HubSsh("local", "", str(root))
    base = Path(await ssh.base_dir_for(str(tmp_path / "project")))
    dest = Path(await ssh.dir_for("hub-0123456789abcdef"))
    upload = archive(tmp_path / "upload.tar", directories=[("src", 0o644)],
                     files=[("src/data", b"payload", 0o601)])

    previous = os.umask(0o133)
    try:
        await ssh.put(str(base), upload)
        assert mode(base / "src") == 0o744
        assert mode(base / "src/data") == 0o601
        (base / "src").chmod(0o644)
        await ssh.copy_dir(str(base), str(dest))
        (dest / hw.PROMPT_DIR).mkdir(mode=0)
        rel = await ssh.put_prompt(str(dest), b"prompt", tmp_path)
    finally:
        os.umask(previous)

    for path in (root, base, dest, dest / "src", dest / hw.PROMPT_DIR):
        assert mode(path) & 0o700 == 0o700
    assert mode(dest / "src") == 0o744
    assert (dest / "src/data").read_bytes() == b"payload"
    assert mode(dest / "src/data") == 0o601
    assert (dest / rel).read_bytes() == b"prompt"
    assert mode(dest / rel) == 0o600


@pytest.mark.asyncio
async def test_local_hub_refuses_links_for_upload_copy_and_prompt(tmp_path):
    root = tmp_path / "workspaces"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    outside.chmod(0o555)
    ssh = hw.HubSsh("local", "", str(root))
    dest = Path(await ssh.dir_for("hub-0123456789abcdef"))
    base = Path(await ssh.base_dir_for(str(tmp_path / "project")))
    dest.mkdir()
    (dest / "external").symlink_to(outside, target_is_directory=True)
    (dest / hw.PROMPT_DIR).symlink_to(outside, target_is_directory=True)
    upload = archive(tmp_path / "upload.tar", files=[("external/new", b"secret", 0o644)])
    await ssh.put(str(base), upload)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)

    with pytest.raises(hw.HubWorkspaceError):
        await ssh.put(str(alias / dest.name), upload)
    with pytest.raises(hw.HubWorkspaceError):
        await ssh.put(str(dest), upload)
    with pytest.raises(hw.HubWorkspaceError):
        await ssh.copy_dir(str(base), str(dest))
    with pytest.raises(hw.HubWorkspaceError):
        await ssh.put_prompt(str(dest), b"prompt", tmp_path)

    assert mode(outside) == 0o555
    assert not list(outside.iterdir())


@pytest.mark.asyncio
async def test_empty_persistent_base_uses_existing_transport_methods(tmp_path, monkeypatch):
    local = tmp_path / "worktree"
    local.mkdir()
    ssh = hw.HubSsh("local", "", str(tmp_path / "workspaces"))
    transport = SimpleNamespace(base_dir_for=ssh.base_dir_for, assert_file_policy=ssh.assert_file_policy,
                                put=ssh.put, delete_files=ssh.delete_files, copy_dir=ssh.copy_dir)
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    dest = await ssh.dir_for("hub-0123456789abcdef")
    assert await hw.provision_from_base(transport, local, str(local), hw.UploadPlan(), dest) == (0, 0)
    assert not list(Path(dest).iterdir())
    assert mode(Path(dest)) & 0o700 == 0o700


def test_git_never_uses_parent_repository_for_orphan(tmp_path, monkeypatch):
    parent = tmp_path / "repo"
    parent.mkdir()
    orphan = parent / "worker"
    orphan.mkdir()
    git = ["git", "-C", str(parent)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "-c", "user.name=Tester", "-c", "user.email=test@example.org",
                    "commit", "--allow-empty", "-qm", "synthetic root"], check=True)
    (orphan / "output").write_bytes(b"work")
    monkeypatch.setenv("GIT_DIR", str(parent / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(parent))

    assert hw._git_out(orphan, "rev-parse", "HEAD").returncode
    with pytest.raises(hw.HubWorkspaceError, match="cannot stage"):
        hw.commit_sync(orphan, ["output"], [], "no commit")
    assert subprocess.check_output([*git, "diff", "--cached", "--name-only"]) == b""
    assert hw.plan_upload(orphan, known=[]).manifest == {"output": digest(b"work")}


@pytest.mark.parametrize("metadata", ["gitfile", "directory", "ancestor"])
def test_broken_git_allows_enumeration_but_refuses_provenance(tmp_path, metadata):
    root = tmp_path / "worktree"
    root.mkdir()
    marker = root / ".git"
    if metadata == "gitfile":
        marker.write_text("gitdir: ../missing/worktrees/worktree\n")
    else:
        marker.mkdir()
    if metadata == "ancestor":
        root = root / "nested"
        root.mkdir()
    (root / "output").write_bytes(b"local")
    plan = hw.plan_upload(root, known=[])
    assert plan.manifest == {"output": digest(b"local")}
    state = hw.WorkspaceState(hw.WorkspaceState.new_id(), str(root), "")
    with pytest.raises(hw.HubWorkspaceError, match="cannot inspect Git index"):
        hw.capture_inputs(root, state, plan.manifest)
    assert state.input_manifest is None
