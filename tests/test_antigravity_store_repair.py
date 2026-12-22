"""Offline recovery of a CLI rename over the ACP credential link."""

import fcntl
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app import antigravity_auth as auth


def token(expiry="2031-02-01T10:00:00Z", *, account="one", refresh="fixture", access="old"):
    return json.dumps({
        "auth_method": "synthetic",
        "id_token_email": account + "@example.invalid",
        "token": {"refresh_token": refresh, "access_token": access, "expiry": expiry},
    }).encode()


@pytest.fixture
def split(tmp_path):
    legacy = tmp_path / auth.TOKEN_RELATIVE_PATH
    canonical = legacy.parent.with_name("antigravity-acp") / legacy.name
    backup = legacy.with_name(legacy.name + ".pre-acp-link")
    auth.atomic_private_write(canonical, token())
    auth.prepare_acp_token_store(tmp_path)
    auth.atomic_private_write(backup, b"original")
    staged = legacy.with_name("staged")
    staged.write_bytes(token("2031-02-01T11:00:00.123456789Z", access="new"))
    os.replace(staged, legacy)
    return canonical, legacy, backup


@pytest.mark.parametrize("backup_present", [True, False])
@pytest.mark.parametrize("expiry,newer", [
    ("2031-02-01T11:00:00.123456789Z", True),
    ("2031-02-01T12:00:00+02:00", False),
    ("2031-02-01T09:00:00Z", False),
])
def test_refresh(tmp_path, split, backup_present, expiry, newer):
    canonical, legacy, backup = split
    if not backup_present:
        backup.unlink()
    old = canonical.stat()
    candidate = token(expiry, access="new")
    legacy.write_bytes(candidate)
    auth.prepare_acp_token_store(tmp_path)
    assert str(legacy.readlink()) == os.path.relpath(canonical, legacy.parent)
    assert legacy.read_bytes() == canonical.read_bytes() == (candidate if newer else token())
    assert (canonical.stat().st_ino != old.st_ino) == newer
    assert canonical.stat().st_gid == old.st_gid
    assert canonical.stat().st_mode & 0o777 == 0o600
    if backup_present:
        assert backup.read_bytes() == b"original"
    auth.prepare_acp_token_store(tmp_path)


@pytest.mark.parametrize("backup_present", [True, False])
@pytest.mark.parametrize("bad", [
    token(account="two"), token(refresh="other"), token(refresh=""),
    token(None), token("2030-01-01"), token("invalid"), b"", b"{", b"opaque",
], ids=["account", "rotation", "identity", "missing", "naive", "expiry", "empty", "json", "opaque"])
def test_invalid_split_is_untouched(tmp_path, split, backup_present, bad, caplog):
    canonical, legacy, backup = split
    if not backup_present:
        backup.unlink()
    legacy.write_bytes(bad)
    with pytest.raises(ValueError) as error:
        auth.prepare_acp_token_store(tmp_path)
    assert "fixture" not in str(error.value) + caplog.text
    assert canonical.read_bytes() == token() and legacy.read_bytes() == bad
    assert not legacy.is_symlink() and backup.exists() == backup_present


@pytest.mark.parametrize("index", [0, 1, 2])
def test_reject_dangling_links(tmp_path, split, index):
    path = split[index]
    path.unlink()
    path.symlink_to("missing")
    with pytest.raises(ValueError):
        auth.prepare_acp_token_store(tmp_path)
    assert path.is_symlink() and not path.exists()


@pytest.mark.parametrize("index", [0, 1])
def test_replace_failure_is_retryable(tmp_path, split, index, monkeypatch):
    canonical, legacy, backup = split
    candidate = legacy.read_bytes()
    replace = os.replace

    def fail(source, target):
        if target == split[index]:
            raise OSError("injected replacement failure")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match="injected"):
            auth.prepare_acp_token_store(tmp_path)
    assert canonical.read_bytes() == (candidate if index else token())
    assert not legacy.is_symlink() and legacy.read_bytes() == candidate
    assert backup.read_bytes() == b"original"
    assert not list(canonical.parent.glob(".orchestra-*"))
    assert not list(legacy.parent.glob(".oauth-link-*"))
    auth.prepare_acp_token_store(tmp_path)
    assert legacy.is_symlink() and canonical.read_bytes() == candidate


def test_repair_holds_writer_lock_through_relink(tmp_path, split, monkeypatch):
    canonical, legacy, _ = split
    lock = tmp_path / ".gemini/.orchestra-vendor-writer.lock"
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            auth.prepare_acp_token_store(tmp_path)
        assert canonical.read_bytes() == token() and not legacy.is_symlink()

    entered, finish = Event(), Event()
    replace = os.replace

    def pause(source, target):
        if target == legacy:
            entered.set()
            assert finish.wait(3)
        replace(source, target)

    monkeypatch.setattr(os, "replace", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(auth.prepare_acp_token_store, tmp_path)
        try:
            assert entered.wait(3)
            with pytest.raises(BlockingIOError):
                auth.prepare_acp_token_store(tmp_path)
        finally:
            finish.set()
        first.result()
    assert legacy.is_symlink()
    auth.prepare_acp_token_store(tmp_path)


@pytest.mark.parametrize("access", [None, "", "   ", 1, ["invalid"]])
def test_newer_token_needs_access(tmp_path, split, access):
    canonical, legacy, backup = split
    doc = json.loads(legacy.read_bytes())
    if access is None:
        del doc["token"]["access_token"]
    else:
        doc["token"]["access_token"] = access
    candidate = json.dumps(doc).encode()
    legacy.write_bytes(candidate)
    with pytest.raises(ValueError, match="Invalid Antigravity credential evidence"):
        auth.prepare_acp_token_store(tmp_path)
    assert canonical.read_bytes() == token() and legacy.read_bytes() == candidate
    assert backup.read_bytes() == b"original"


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("field", ["auth_method", "refresh_token", "expiry", "access_token"])
def test_duplicate_json_fields_fail_closed(tmp_path, split, index, field):
    path = split[index]
    key = json.dumps(field).encode() + b":"
    path.write_bytes(path.read_bytes().replace(key, key + b'"conflict",' + key))
    before = [p.read_bytes() for p in split]
    with pytest.raises(ValueError, match="Invalid Antigravity credential evidence"):
        auth.prepare_acp_token_store(tmp_path)
    assert [p.read_bytes() for p in split] == before
    assert not split[1].is_symlink()


@pytest.mark.parametrize("index", [0, 1, 2])
def test_hardlinked_file_fails_closed(tmp_path, split, index):
    (tmp_path / "alias").hardlink_to(split[index])
    before = [p.read_bytes() for p in split]
    with pytest.raises(ValueError):
        auth.prepare_acp_token_store(tmp_path)
    assert [p.read_bytes() for p in split] == before
    assert not split[1].is_symlink()


def test_only_vendor_group_can_supersede_canonical_group(monkeypatch):
    from types import SimpleNamespace

    def lookup(name):
        assert name == "agy_oauth"
        return SimpleNamespace(gr_gid=123)

    monkeypatch.setattr(auth.grp, "getgrnam", lookup)
    assert auth._repair_group(100, 123) == 123
    assert auth._repair_group(123, 100) == 123
    assert auth._repair_group(100, 456) == 100

    def absent(name):
        raise KeyError(name)

    monkeypatch.setattr(auth.grp, "getgrnam", absent)
    assert auth._repair_group(100, 123) == 100


@pytest.mark.parametrize("fail_at", ["file", "canonical_dir", "legacy_dir"])
def test_sync_failure_leaves_a_retryable_store(tmp_path, split, monkeypatch, fail_at):
    import stat

    canonical, legacy, backup = split
    candidate = legacy.read_bytes()
    sync = os.fsync
    steps = []

    def interrupted(fd):
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            assert stat.S_IMODE(info.st_mode) == 0o600
            assert canonical.read_bytes() == token()
            step = "file"
        elif info.st_ino == canonical.parent.stat().st_ino:
            assert canonical.read_bytes() == candidate and not legacy.is_symlink()
            step = "canonical_dir"
        else:
            assert info.st_ino == legacy.parent.stat().st_ino and legacy.is_symlink()
            step = "legacy_dir"
        steps.append(step)
        if step == fail_at:
            raise OSError("injected sync failure")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", interrupted)
        with pytest.raises(OSError, match="injected sync failure"):
            auth.prepare_acp_token_store(tmp_path)
    order = ["file", "canonical_dir", "legacy_dir"]
    assert steps == order[:order.index(fail_at) + 1]
    assert legacy.read_bytes() == candidate
    assert backup.read_bytes() == b"original"
    assert not list(canonical.parent.glob(".orchestra-*"))
    auth.prepare_acp_token_store(tmp_path)
    assert legacy.is_symlink() and canonical.read_bytes() == candidate


def test_group_permission_denied_keeps_private_mode(tmp_path, split, monkeypatch):
    canonical, legacy, _ = split
    candidate = legacy.read_bytes()
    attempts = []

    def denied(fd, owner, group):
        attempts.append((owner, group))
        raise PermissionError

    original_gid = canonical.stat().st_gid
    monkeypatch.setattr(os, "fchown", denied)
    auth.prepare_acp_token_store(tmp_path)
    assert attempts == [(-1, original_gid)]
    assert canonical.stat().st_mode & 0o777 == 0o600
    assert legacy.is_symlink() and canonical.read_bytes() == candidate
