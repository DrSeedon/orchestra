#!/usr/bin/env python3
"""Delete stale temporary trees that no process uses (bg cron_command, pattern `TMP_JANITOR:`).

Workers leave multi-GB scratch in /tmp (test trees, source copies, mktemp dirs) and nothing
ever removed it: on the VPS /tmp is the root disk, and about 3.5 GB/day of such scratch was
part of the 01.11.2026 disk-full incident. The owner's standing rule for cleanup without
asking (02.11.2026) is mechanised here: only temporary files that no process uses and
nobody touched for more than 3 days. Everything else is reported, never deleted:

* only direct children of the given roots (default /tmp/* and /var/tmp/*, plus our renamed leftovers),
  owned by the running user, never followed through a symlink; roots must be real paths;
* "touched" is the newest mtime or ctime of anything in the tree, plus atime of regular
  files (a tool read from /tmp every day stays); a time in the future is reported;
* "used" is any process whose cwd, root, exe, open fd, mapped file, argv (relative
  arguments resolved against its cwd) or environment refers to the tree. As an ordinary
  user only argv of other users' processes is readable: their cwd and fds are not seen;
* a Git repository, worktree or bare repository anywhere inside (except pytest fixture
  repos under pytest-*/popen-gw* directories), a socket, FIFO or device node, a mount
  point or another filesystem, files of another owner, a `.orchestra-keep` marker, or a
  system name (systemd-private-*, tmux-*, ...) keep the tree. Stale big ones go to the
  owner. With --dead-sockets a socket nobody listens on (absent from /proc/net/unix) is an
  ordinary file; that switch is the owner's decision.

A tree is renamed to a hidden name before deletion, so a worker that recreates the same
name meanwhile gets a fresh directory. Without --apply nothing is deleted. Stdlib only.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import shutil
import stat
import sys
import tempfile
import time
from bisect import bisect_left
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

DEFAULT_ROOTS = ("/tmp", "/var/tmp")
DEFAULT_MIN_AGE_DAYS = 3.0
KEEP_MARKER = ".orchestra-keep"
TRASH_PREFIX = ".tmp-janitor-"
PROTECTED_NAMES = (
    "systemd-private-*", "snap-private-tmp", "tmux-*", "ssh-*", "pulse-*", "dbus-*",
    "*.sock", "*.socket", "*.pid", "*.lock",
)
# Repositories below such directories are pytest fixtures, not somebody's work.
FIXTURE_PARTS = ("pytest*", "popen-gw*")
# A tree this large is reported instead of walked further.
MAX_ENTRIES = 2_000_000
# Bound how many renamed trees stay in .tmp-janitor-* between pre- and post-rename checks.
DELETE_BATCH_SIZE = 5_000
FUTURE_SLACK_SECONDS = 86400
REMIND_SECONDS = 7 * 86400
_PATH_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
GIB = 1024 ** 3


def _gib(value: int) -> str:
    return f"{value / GIB:.2f} ГБ"


class Tree:
    __slots__ = ("path", "bytes", "entries", "newest", "skip")

    def __init__(self, path: str):
        self.path = path
        self.bytes = 0
        self.entries = 0
        self.newest = 0.0
        self.skip = ""


class Host:
    """One snapshot of socket bindings and mount points."""

    def __init__(self, bound_sockets: set[str], mount_points: set[str], *,
                 unknown_sockets: bool = False):
        # Absolute bound paths, plus the bare names of sockets bound by a relative path:
        # /proc/net/unix records the path as given to bind(), so those match by name.
        self.bound_sockets = bound_sockets
        # Test containment in constant time even on hosts with many mounts.
        self.mount_ancestors: set[str] = set()
        for point in mount_points:
            while point and point not in self.mount_ancestors:
                self.mount_ancestors.add(point)
                point = os.path.dirname(point)
        self.unknown_sockets = unknown_sockets

    def socket_bound(self, path: str) -> bool:
        return path in self.bound_sockets or os.path.basename(path) in self.bound_sockets

    @classmethod
    def read(cls) -> "Host":
        bound: set[str] = set()
        unknown = False
        try:
            lines = Path("/proc/net/unix").read_text(errors="surrogateescape").splitlines()
            unknown = not lines
            for line in lines[1:]:
                parts = line.split(maxsplit=7)
                if len(parts) == 8:
                    # An @ prefix can also be a relative filesystem name.
                    name = parts[7]
                    bound.add(os.path.normpath(name) if name.startswith("/") else os.path.basename(name))
        except OSError:
            unknown = True  # listeners unknown: every socket counts as live
        mounts: set[str] = set()
        try:
            for line in Path("/proc/self/mountinfo").read_text(errors="replace").splitlines():
                parts = line.split()
                if len(parts) > 4:
                    mounts.add(_unescape(parts[4]))
        except OSError:
            pass
        return cls(bound, mounts, unknown_sockets=unknown)


def _unescape(value: str) -> str:
    # mountinfo escapes space, tab, newline and backslash as \ooo.
    out, index = [], 0
    while index < len(value):
        if value[index] == "\\" and value[index + 1:index + 4].isdigit():
            out.append(chr(int(value[index + 1:index + 4], 8)))
            index += 4
        else:
            out.append(value[index])
            index += 1
    return "".join(out)


def _is_fixture(path: str, top: str) -> bool:
    parts = os.path.relpath(path, top).split(os.sep)
    return any(fnmatch.fnmatch(part, pattern) for part in parts for pattern in FIXTURE_PARTS)


def inspect_tree(path: str, uid: int, host: Host, *, dead_sockets: bool = False,
                 renamed_from: str | None = None) -> Tree:
    """Size, newest change and the first reason this tree must not be deleted."""
    tree = Tree(path)
    try:
        top = os.lstat(path)
        device = os.lstat(os.path.dirname(path)).st_dev
    except OSError as error:
        tree.skip = f"не читается: {error.strerror}"
        return tree
    if stat.S_ISLNK(top.st_mode):
        tree.skip = "символьная ссылка"
        return tree
    if top.st_uid != uid:
        tree.skip = "чужой владелец"
        return tree
    original = _original_path(path)
    name = os.path.basename(original)
    if any(fnmatch.fnmatch(name, pattern) for pattern in PROTECTED_NAMES):
        tree.skip = "системное имя"
        return tree
    if path in host.mount_ancestors:
        tree.skip = "внутри точка монтирования"
    stack = [(path, top)]
    while stack:
        current, info = stack.pop()
        tree.entries += 1
        tree.bytes += info.st_blocks * 512
        mode = info.st_mode
        # Our own rename changes only the top inode's ctime. Its age was
        # checked immediately before rename. Descendants still count in full.
        ctime = 0 if renamed_from and current == path else info.st_ctime
        tree.newest = max(tree.newest, info.st_mtime, ctime)
        if stat.S_ISREG(mode):
            tree.newest = max(tree.newest, info.st_atime)
        other_device = info.st_dev != device
        if not tree.skip:
            if info.st_uid != uid:
                tree.skip = f"внутри файл другого владельца: {current}"
            elif other_device:
                tree.skip = f"внутри другая файловая система: {current}"
            elif stat.S_ISSOCK(mode):
                # bind() records the name at bind time even after a rename.
                suffix = current[len(path):]
                if (not dead_sockets or host.unknown_sockets or host.socket_bound(current)
                        or (original != path and host.socket_bound(original + suffix))
                        or (renamed_from and host.socket_bound(renamed_from + suffix))):
                    tree.skip = f"внутри сокет: {current}"
            elif stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
                tree.skip = f"внутри канал или устройство: {current}"
        if tree.entries >= MAX_ENTRIES:
            tree.skip = tree.skip or f"больше {MAX_ENTRIES} файлов, не обойдён целиком"
            break
        if not stat.S_ISDIR(mode) or other_device:
            continue
        children: list[tuple[str, os.stat_result]] = []
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        children.append((entry.path, entry.stat(follow_symlinks=False)))
                    except OSError:
                        tree.skip = tree.skip or f"не читается: {entry.path}"
        except OSError:
            tree.skip = tree.skip or f"не читается: {current}"
        names = {os.path.basename(child) for child, _ in children}
        repo = ".git" in names or {"HEAD", "objects", "refs"} <= names
        if repo and not tree.skip and not _is_fixture(current, path):
            where = "" if current == path else f": {current}"
            tree.skip = f"Git-репозиторий или worktree, может быть несохранённая работа{where}"
        if KEEP_MARKER in names and current == path and not tree.skip:
            tree.skip = f"есть метка {KEEP_MARKER}"
        stack.extend(children)
    return tree


def _root_prefix(root: str) -> str:
    return "/" if root == "/" else root + "/"


def _process_refs(
    proc: Path = Path("/proc"),
    roots: Iterable[str] | None = None,
) -> list[tuple[int, str]]:
    """Every path-like reference of every readable process: (pid, text).

    When ``roots`` is given, skips lines/blobs that cannot mention any root
    (e.g. ``/usr/lib/...`` mappings in ``/proc/<pid>/maps``), cutting a full
    host scan from ~90k tuples to only references touching the target roots.
    """
    refs: list[tuple[int, str]] = []
    own = os.getpid()
    root_prefixes: tuple[str, ...] = tuple(
        _root_prefix(os.path.normpath(r)) for r in roots
    ) if roots is not None else ()
    root_prefixes_bytes: tuple[bytes, ...] = tuple(
        os.fsencode(p) for p in root_prefixes
    )

    def _matches_roots(text: str) -> bool:
        return not root_prefixes or any(p in text for p in root_prefixes)

    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == own:
            continue
        pid = int(entry.name)
        cwd = ""
        for link in ("cwd", "root", "exe"):
            try:
                target = os.readlink(entry / link)
            except OSError:
                continue
            if link == "cwd":
                cwd = target
            if _matches_roots(target):
                refs.append((pid, target))
        try:
            for fd in (entry / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if _matches_roots(target):
                    refs.append((pid, target))
        except OSError:
            pass
        try:
            maps_raw = (entry / "maps").read_bytes()
        except OSError:
            maps_raw = b""
        if maps_raw and (
            not root_prefixes_bytes
            or any(pb in maps_raw for pb in root_prefixes_bytes)
        ):
            for line in maps_raw.decode("utf-8", errors="replace").splitlines():
                if root_prefixes and not any(p in line for p in root_prefixes):
                    continue
                parts = line.split(maxsplit=5)
                if len(parts) == 6:
                    refs.append((pid, parts[5]))
        for blob in ("cmdline", "environ"):
            try:
                raw_blob = (entry / blob).read_bytes()
            except OSError:
                continue
            if not raw_blob:
                continue
            # Relative cmdline args can resolve into a root when cwd is that root
            # or a parent of it, so only pre-skip environ when no root prefix appears.
            if (
                blob == "environ"
                and root_prefixes_bytes
                and not any(pb in raw_blob for pb in root_prefixes_bytes)
            ):
                continue
            for raw in raw_blob.split(b"\0"):
                item = os.fsdecode(raw)
                if not item:
                    continue
                if "/" in item and _matches_roots(item):
                    refs.append((pid, item))
                if blob == "cmdline" and cwd:
                    # `cd /tmp && python3 x/serve.py` names x only relative to its cwd.
                    for token in (item, item.partition("=")[2]):
                        if token and not token.startswith(("/", "-")):
                            resolved = os.path.normpath(os.path.join(cwd, token))
                            if _matches_roots(resolved):
                                refs.append((pid, resolved))
    return refs


def _mentions(text: str, path: str) -> bool:
    start = text.find(path)
    while start != -1:
        end = start + len(path)
        if end == len(text) or text[end] == "/" or text[end] not in _PATH_CHARS:
            before = text[start - 1] if start else ""
            if not before or before not in _PATH_CHARS:
                return True
        start = text.find(path, start + 1)
    return False


def holders(path: str, refs: Iterable[tuple[int, str]]) -> list[int]:
    return sorted({pid for pid, text in refs if _mentions(text, path)})


class _HolderIndex:
    """Index the first component after each root, including spaces and punctuation.

    A reference can match several names (e.g. "a" and "a b" in "a b/file").
    Search only the contiguous range with the requested prefix, applying the
    same end boundary as _mentions. Never rescan all blobs for unusual names.
    """

    def __init__(self, refs: Iterable[tuple[int, str]], roots: Iterable[str]):
        self._pids: dict[str, set[int]] = {}
        prefixes = [_root_prefix(root) for root in roots]
        for pid, text in refs:
            for prefix in prefixes:
                start = text.find(prefix)
                while start != -1:
                    if not start or text[start - 1] not in _PATH_CHARS:
                        end = text.find("/", start + len(prefix))
                        key = text[start:] if end == -1 else text[start:end]
                        self._pids.setdefault(key, set()).add(pid)
                    start = text.find(prefix, start + 1)
        self._keys = sorted(self._pids)

    def holders(self, path: str) -> list[int]:
        pids: set[int] = set()
        for i in range(bisect_left(self._keys, path), len(self._keys)):
            key = self._keys[i]
            if not key.startswith(path):
                break
            if len(key) == len(path) or key[len(path)] not in _PATH_CHARS:
                pids.update(self._pids[key])
        return sorted(pids)

    def tree_holders(self, path: str) -> list[int]:
        original = _original_path(path)
        return self.holders(path) or (self.holders(original) if original != path else [])


def real_roots(roots: Iterable[str]) -> list[str]:
    """/proc shows resolved paths, so a symlinked root would blind the holder check."""
    checked = []
    for root in roots:
        if not os.path.isabs(root):
            raise ValueError(f"root must be absolute: {root}")
        normal = os.path.normpath(root)
        if os.path.islink(normal) or os.path.realpath(normal) != normal:
            raise ValueError(f"root must be a real directory, not through a symlink: {root}")
        checked.append(normal)
    return checked


def candidates(roots: Iterable[str]) -> list[str]:
    found: list[str] = []
    for root in real_roots(roots):
        # Propagate scan errors so a missing root cannot mark the job successful.
        with os.scandir(root) as entries:
            found.extend(sorted(
                entry.path for entry in entries
                if not entry.name.startswith(".") or _leftover_name(entry.name)
            ))
    return found


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _leftover_name(name: str) -> str:
    """Recover only our PID-prefixed rename format, through normal safety checks."""
    if name.startswith(TRASH_PREFIX):
        pid, _, original = name[len(TRASH_PREFIX):].partition("-")
        if pid.isascii() and pid.isdigit() and not original.startswith("."):
            return original
    return ""


def _original_path(path: str) -> str:
    name = _leftover_name(os.path.basename(path))
    return os.path.join(os.path.dirname(path), name) if name else path


def run(args: argparse.Namespace, now: float | None = None,
        refs_source: Callable[[], list[tuple[int, str]]] | None = None,
        host: Host | None = None) -> dict:
    now = time.time() if now is None else now
    if not math.isfinite(now):
        raise ValueError("invalid clock")
    if not math.isfinite(args.min_age_days) or args.min_age_days < DEFAULT_MIN_AGE_DAYS:
        raise ValueError("--min-age-days must be finite and at least 3")
    uid = os.getuid()
    read_host = Host.read if host is None else lambda: host
    initial_host = read_host()
    cutoff = now - args.min_age_days * 86400
    roots = real_roots(args.root)
    report = {"deleted": [], "kept": [], "owner": [], "errors": []}
    fetch_refs = refs_source if refs_source is not None else lambda: _process_refs(roots=roots)
    index = _HolderIndex(fetch_refs(), roots)
    big = args.report_mb * 2**20
    dead = getattr(args, "dead_sockets", False)
    exclusions = getattr(args, "exclude_name", ())
    pending: list[dict] = []
    for path in candidates(roots):
        if exclusions:
            name = os.path.basename(path)
            original = _leftover_name(name)
            if any(fnmatch.fnmatchcase(name, pattern)
                   or (original and fnmatch.fnmatchcase(original, pattern))
                   for pattern in exclusions):
                continue
        tree = inspect_tree(path, uid, initial_host, dead_sockets=dead)
        item = {"path": path, "bytes": tree.bytes, "newest": tree.newest}
        if tree.skip in ("чужой владелец", "символьная ссылка", "системное имя"):
            continue
        if not tree.skip and tree.newest > now + FUTURE_SLACK_SECONDS:
            tree.skip = "время изменения в будущем"
        if tree.skip:
            stale = tree.newest < cutoff or tree.skip == "время изменения в будущем"
            marked = tree.skip.startswith("есть метка")
            bucket = "owner" if stale and tree.bytes >= big and not marked else "kept"
            report[bucket].append({**item, "reason": tree.skip})
            continue
        if tree.newest >= cutoff:
            report["kept"].append({**item, "reason": "менялось меньше срока назад"})
            continue
        users = index.tree_holders(path)
        if users:
            report["kept"].append({**item, "reason": f"используется процессами {users[:5]}"})
            continue
        if not args.apply:
            report["deleted"].append({**item, "dry_run": True})
            continue
        pending.append(item)
    if pending:
        for offset in range(0, len(pending), DELETE_BATCH_SIZE):
            batch = pending[offset:offset + DELETE_BATCH_SIZE]
            _delete_batch_checked(
                batch, roots, uid, read_host, cutoff, fetch_refs, dead, now, args.log, report,
            )
    return report


def _delete_batch_checked(
    batch: list[dict],
    roots: list[str],
    uid: int,
    read_host: Callable[[], Host],
    cutoff: float,
    fetch_refs: Callable[[], list[tuple[int, str]]],
    dead: bool,
    now: float,
    log_path: str | None,
    report: dict,
) -> None:
    """Check each batch with one process snapshot before rename and one after."""
    pre_index = _HolderIndex(fetch_refs(), roots)
    host = read_host()
    renamed: list[tuple[dict, str]] = []
    pid = os.getpid()
    for item in batch:
        path = item["path"]
        again = inspect_tree(path, uid, host, dead_sockets=dead)
        if again.skip or again.newest >= cutoff or pre_index.tree_holders(path):
            report["kept"].append({**item, "reason": "изменилось во время проверки"})
            continue
        # Keep the original suffix on retries, even when a PID is reused.
        name = os.path.basename(_original_path(path))
        trash = os.path.join(os.path.dirname(path), f"{TRASH_PREFIX}{pid}-{name}")
        if trash == path:
            trash = os.path.join(os.path.dirname(path), f"{TRASH_PREFIX}0{pid}-{name}")
        try:
            if os.path.lexists(trash):
                raise FileExistsError(trash)
            os.rename(path, trash)
        except OSError as error:
            report["errors"].append({**item, "reason": f"{type(error).__name__}: {error}"})
            continue
        renamed.append((item, trash))
    if not renamed:
        return
    # A process holding any tree by cwd or fd now shows the trash name.
    try:
        post_index = _HolderIndex(fetch_refs(), roots)
        post_host = read_host()
    except OSError as error:
        # Without a second snapshot the entire batch must be restored.
        report["errors"].append({"path": "process scan", "reason": str(error)})
        post_index = None
        post_host = host
    for item, trash in renamed:
        path = item["path"]
        # Catch new descendants and binds during the batch, including a
        # relative bind whose name cannot be inferred from the process table.
        final = inspect_tree(trash, uid, post_host, dead_sockets=dead, renamed_from=path)
        if (final.skip or final.newest >= cutoff or post_index is None
                or post_index.holders(trash) or post_index.tree_holders(path)):
            try:
                if os.path.lexists(path):
                    raise FileExistsError(path)
                os.rename(trash, path)
            except OSError as error:
                report["errors"].append({
                    **item,
                    "reason": f"занят после переименования, оставлен как {trash}: {error}",
                })
                continue
            report["kept"].append({**item, "reason": "занят после переименования"})
            continue
        try:
            _remove(trash)
        except OSError as error:
            report["errors"].append({
                **item,
                "reason": f"{type(error).__name__}: {error} (retry after safety checks: {trash})",
            })
            continue
        report["deleted"].append(item)
        if log_path:
            _append_log(Path(log_path), {**item, "deleted_at": now})


def _delete_checked(path, uid, host, cutoff, refs_source, dead) -> str:
    # Keep single-item callers on the same safety checks as the batch path.
    report = {"deleted": [], "kept": [], "errors": []}
    _delete_batch_checked([{"path": path}], [os.path.dirname(path)], uid, lambda: host,
                          cutoff, refs_source, dead, time.time(), None, report)
    if report["errors"]:
        return report["errors"][0]["reason"]
    if report["kept"]:
        return "kept:" + report["kept"][0]["reason"]
    return "deleted"


def _append_log(path: Path, record: dict) -> None:
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        pass  # the deletion already happened; a full disk must not turn it into a failure


def _load_reported(path: str | None) -> dict[str, float]:
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    reported = data.get("owner_reported", {}) if isinstance(data, dict) else {}
    if not isinstance(reported, dict):
        return {}
    return {
        key: value for key, value in reported.items()
        if isinstance(value, (int, float)) and 0 <= value <= sys.float_info.max
    }


def _save_reported(path: str, reported: dict[str, float], now: float) -> None:
    directory = os.path.dirname(path) or "."
    fd, temp = tempfile.mkstemp(prefix=".tmp_janitor-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"owner_reported": reported, "last_success_at": now}, stream, sort_keys=True)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def remember_owner(report: dict, state: str | None, now: float) -> int | None:
    """How many owner items are new or due again; the daily job must not nag daily."""
    if not state or report["errors"]:
        return None
    reported = _load_reported(state)
    fresh = [
        item["path"] for item in report["owner"]
        if item["path"] not in reported or now - reported[item["path"]] >= REMIND_SECONDS
    ]
    current = {item["path"] for item in report["owner"]}
    kept = {path: ts for path, ts in reported.items() if path in current}
    kept.update({path: now for path in fresh})
    _save_reported(state, kept, now)
    return len(fresh)


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "?"


def render(report: dict, apply: bool, report_mb: int, fresh_owner: int | None = None) -> list[str]:
    """`fresh_owner` is how many owner items were not reported recently (None: all)."""
    lines: list[str] = []
    deleted = sum(item["bytes"] for item in report["deleted"])
    verb = "удалено" if apply else "можно удалить (пробный прогон)"
    for item in report["deleted"]:
        lines.append(f"  - {_gib(item['bytes'])} {item['path']} (менялось {_when(item['newest'])})")
    for item in report["owner"]:
        lines.append(f"  ? {_gib(item['bytes'])} {item['path']}: {item['reason']}")
    for item in report["errors"]:
        lines.append(f"  ! {item['path']}: {item['reason']}")
    fresh = len(report["owner"]) if fresh_owner is None else fresh_owner
    loud = (deleted and deleted >= report_mb * 2**20) or fresh or report["errors"]
    head = f"{verb} {len(report['deleted'])} шт., {_gib(deleted)}"
    if report["owner"]:
        head += f"; нужно решение владельца: {len(report['owner'])} шт., "
        head += _gib(sum(item["bytes"] for item in report["owner"]))
        if fresh_owner is not None and fresh < len(report["owner"]):
            head += f" (новых {fresh}, остальные уже сообщены)"
    if report["errors"]:
        head += f"; ошибок удаления: {len(report['errors'])}"
    prefix = "TMP_JANITOR: " if loud else "tmp-janitor: "
    return [prefix + head, *lines]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # The scheduled job matches raw output before the exit status is added.
        super().error(f"TMP_JANITOR: {message}")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", action="append", help="directory whose direct children are checked")
    parser.add_argument("--exclude-name", action="append", default=[], metavar="GLOB",
                        help="skip direct children by case-sensitive basename, including original "
                        "names of renamed leftovers (repeatable, quote shell patterns)")
    parser.add_argument("--min-age-days", type=float, default=DEFAULT_MIN_AGE_DAYS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="really delete")
    mode.add_argument("--dry-run", action="store_true", help="preview without changing state (default)")
    parser.add_argument("--dead-sockets", action="store_true",
                        help="a socket nobody listens on does not keep a tree (owner's decision)")
    parser.add_argument("--log", help="append one JSON line per deleted tree")
    parser.add_argument("--state", help="record weekly reminders and last_success_at (Unix seconds) "
                        "after a successful --apply")
    parser.add_argument("--report-mb", type=int, default=100,
                        help="print the TMP_JANITOR: alert only above this many MB")
    args = parser.parse_args(argv)
    args.root = args.root or list(DEFAULT_ROOTS)
    try:
        report = run(args)
    except ValueError as error:
        parser.error(str(error))
    except OSError as error:
        print(f"TMP_JANITOR: scan failed: {error}", file=sys.stderr)
        return 1
    fresh = None
    if args.apply:
        try:
            fresh = remember_owner(report, args.state, time.time())
        except OSError as error:
            report["errors"].append({"path": args.state, "reason": f"state update failed: {error}"})
    print("\n".join(render(report, args.apply, args.report_mb, fresh)))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
