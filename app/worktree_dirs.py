"""Linux directory operations for disposable worktrees and Hub workspaces."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path


_PATH_DIR = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
_OWNER_RWX = stat.S_IRWXU


def _mount_id(fd: int) -> str:
    # st_dev also matches bind mounts of the same filesystem.
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return line.split()[1]
    raise OSError(errno.ENOTSUP, "directory mount identity is unavailable")


def _check_directory(fd: int, mount: str, name: str) -> int:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid():
        raise PermissionError(errno.EPERM, "directory has a different owner", name)
    if _mount_id(fd) != mount:
        raise OSError(errno.EXDEV, "directory crosses a mount boundary", name)
    return stat.S_IMODE(info.st_mode)


def _ensure_owner_mode(fd: int, mode: int) -> None:
    if mode & _OWNER_RWX != _OWNER_RWX:
        # An O_PATH descriptor pins even a mode-000 directory. Linux fchmod
        # cannot use O_PATH; this procfs link addresses that same open inode.
        os.chmod(f"/proc/self/fd/{fd}", mode | _OWNER_RWX)


@contextmanager
def temporary_owner_access(fd: int):
    """Keep the original inode pinned until residue removal succeeds or fails."""
    before = os.fstat(fd)
    mode = stat.S_IMODE(before.st_mode)
    if mode & _OWNER_RWX == _OWNER_RWX:
        yield
        return
    if mode & (stat.S_ISUID | stat.S_ISGID):
        raise PermissionError("cannot safely restore special directory permissions")
    pinned = os.dup(fd)
    try:
        _ensure_owner_mode(pinned, mode)
        yield
    except BaseException:
        current = os.fstat(pinned)
        if (current.st_nlink and current.st_uid == before.st_uid
                and stat.S_IMODE(current.st_mode) == mode | _OWNER_RWX):
            os.chmod(f"/proc/self/fd/{pinned}", mode)
        raise
    finally:
        os.close(pinned)


def _open_directory(parent: int, name: str, *, mount: str | None = None,
                    create: bool = False, mode: int = 0o777, repair: bool = False,
                    preserve_mode: bool = False) -> int:
    created = False
    try:
        fd = os.open(name, _PATH_DIR, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, mode, dir_fd=parent)
            created = True
        except FileExistsError:
            pass
        fd = os.open(name, _PATH_DIR, dir_fd=parent)
    try:
        if mount is not None or created:
            current = _check_directory(fd, mount if mount is not None else _mount_id(parent), name)
            if created and preserve_mode:
                os.chmod(f"/proc/self/fd/{fd}", mode | _OWNER_RWX)
            elif repair or created:
                _ensure_owner_mode(fd, current)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def workspace_directory(path: Path, *, create: bool = False, mode: int = 0o777, repair: bool = False):
    """Pin the root through a link-free path. Existing ancestors are opened read-only."""
    parts = path.absolute().parts[1:]
    if not parts or ".." in parts:
        raise OSError(errno.EINVAL, "invalid workspace directory", path)
    fd = os.open("/", _PATH_DIR)
    try:
        for index, name in enumerate(parts):
            final = index == len(parts) - 1
            child = _open_directory(fd, name, mount=_mount_id(fd) if final else None,
                                    create=create, mode=mode, repair=final and repair)
            previous, fd = fd, child
            os.close(previous)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def workspace_subdirectory(root: int, relative: Path, *, create: bool = False,
                           mode: int = 0o777, repair: bool = False, preserve_mode: bool = False):
    """Pin an owned descendant, repairing only directories on this path."""
    if relative.is_absolute() or ".." in relative.parts:
        raise OSError(errno.EINVAL, "invalid workspace subdirectory", relative)
    mount = _mount_id(root)
    fd = os.dup(root)
    try:
        for name in relative.parts:
            child = _open_directory(fd, name, mount=mount, create=create, mode=mode,
                                    repair=repair, preserve_mode=preserve_mode)
            previous, fd = fd, child
            os.close(previous)
        yield fd
    finally:
        os.close(fd)


def open_regular(parent: int, name: str):
    """Open a regular file in a pinned directory without following its name."""
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise OSError(errno.EINVAL, "workspace path is not a regular file", name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise OSError(errno.EAGAIN, "workspace file changed during open", name)
        if _mount_id(fd) != _mount_id(parent):
            raise OSError(errno.EXDEV, "file crosses a mount boundary", name)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def stream_sha256(source) -> str:
    digest = hashlib.sha256()
    for data in iter(lambda: source.read(65536), b""):
        digest.update(data)
    return digest.hexdigest()


def install_regular(parent: int, name: str, source, mode: int, *,
                    digest: str | None = None, mtime_ns: int | None = None,
                    replace_symlink: bool = False) -> None:
    """Publish a complete regular file by rename within its pinned parent."""
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not (stat.S_ISREG(info.st_mode) or (replace_symlink and stat.S_ISLNK(info.st_mode))):
            raise OSError(errno.EINVAL, "workspace path is not a regular file", name)
    temp = f".hub-upload-{uuid.uuid4().hex}"
    fd = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "w+b") as output:
            shutil.copyfileobj(source, output, length=65536)
            output.flush()
            if digest is not None:
                output.seek(0)
                if stream_sha256(output) != digest:
                    raise OSError(errno.EIO, "workspace file checksum mismatch", name)
            os.fchmod(fd, mode)
            if mtime_ns is not None:
                os.utime(fd, ns=(mtime_ns, mtime_ns))
            os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temp, dir_fd=parent)
        except FileNotFoundError:
            pass


def ensure_owner_tree(path: Path) -> None:
    """Add owner rwx to owned directories under path without crossing links or mounts.

    Symlinks and other non-directory entries are skipped. A missing root, an
    unsafe component or a traversal failure raises OSError. Earlier permissions
    repairs may already have taken effect when a later directory fails.
    """
    with workspace_directory(path, repair=True) as root:
        _ensure_owner_subtree(root)


def _ensure_owner_subtree(root: int) -> None:
    """Repair descendants of an already checked and writable root."""
    mount = _mount_id(root)
    pending = []

    def scan(fd: int):
        reader = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        try:
            pending.append((reader, os.scandir(reader)))
        except BaseException:
            os.close(reader)
            raise

    def close_scan():
        reader, entries = pending.pop()
        entries.close()
        os.close(reader)

    scan(root)
    try:
        while pending:
            parent, entries = pending[-1]
            entry = next(entries, None)
            if entry is None:
                close_scan()
            elif entry.is_dir(follow_symlinks=False):
                child = _open_directory(parent, entry.name, mount=mount, repair=True)
                try:
                    scan(child)
                finally:
                    os.close(child)
    finally:
        while pending:
            close_scan()
