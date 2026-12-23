"""Narrow recovery of pre-migration worker ownership for forced archival."""

import json
import os
import re
import sqlite3
import stat
import subprocess
from datetime import datetime
from importlib.util import MAGIC_NUMBER
from pathlib import Path
from typing import Callable

from app import db, workspace as ws
from app.cross_repo import cross_repo_note
from app.workspace import WorktreeRemovalError
from app.worktree_dirs import open_regular, workspace_directory, workspace_subdirectory


def _merged_worker(session_id: str, scope: str, name: str, branch: str) -> dict | None:
    from app.merge_operations import _hash, _head_matches

    # Never search backwards for a convenient success after a newer operation.
    with db._conn() as connection:
        row = connection.execute(
            "SELECT * FROM merge_operations WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    if row is None:
        return None
    if (row["scope"] != scope or row["worker_name"] != name
            or row["operation_type"] != "merge" or row["state"] != "SUCCEEDED"
            or row["commit_point"] != "REACHED" or row["finalization_stage"] != "APPLIED"
            or not row["finished_at"] or row["accepted_worker_branch"] != branch
            or row["terminal_worker_branch"] != branch):
        raise WorktreeRemovalError("missing completed merge for this worker")
    request = json.loads(row["request_json"])
    result = json.loads(row["result_json"])
    final = json.loads(row["finalization_json"])
    git = result["git"]
    if (_hash(request) != row["request_hash"] or _hash(result) != row["result_hash"]
            or request["name"] != name or request["scope"] != scope
            or request.get("merge_schema_version") != 2
            or not _head_matches(str(request["expected_head"]), str(git["worker_head"]))
            or (request["target"] or row["accepted_base_branch"]) != git["target_branch"]
            or request["task_outcome"] != final["outcome"] or result.get("error")
            or result["operation_state"] != "SUCCEEDED" or result["commit_point"] != "REACHED"
            or result["operation_id"] != row["operation_id"] or result["finalization"] != final
            or final["operation_id"] != row["operation_id"] or final["session_id"] != session_id
            or final["scope"] != scope or final["stage"] != "APPLIED"
            or git["status"] != "SUCCEEDED" or git["worker_branch"] != branch
            or git["worker_head"] != row["accepted_worker_head"]
            or git["target_after"] != row["terminal_worker_head"]
            or any(git[key] != final[key] for key in
                   ("target_branch", "target_before", "target_after", "worker_head"))
            or not all(re.fullmatch(r"[a-f0-9]{40}", final[key]) for key in
                       ("target_before", "target_after", "worker_head", "expected_tree"))):
        raise WorktreeRemovalError("inconsistent worker merge evidence")
    return final


def _direct_child(scope: Path, wt: Path, name: str) -> Path:
    ws._check_removal_path(scope)
    ws._check_removal_path(wt)
    if (ws._present(scope / ".git") or wt.name != name or wt.parent.parent != ws.WORKTREE_ROOT
            or scope.is_relative_to(wt) or wt.is_relative_to(scope)):
        raise WorktreeRemovalError("invalid legacy worker scope or worktree")
    candidate = None
    # Compare forward only. Even a second matching symlink makes ownership ambiguous.
    with os.scandir(scope) as entries:
        for index, entry in enumerate(entries):
            if index >= 128:
                raise WorktreeRemovalError("legacy scope too large to verify")
            if ws._slugify(entry.path) != wt.parent.name:
                continue
            if candidate is not None or not entry.is_dir(follow_symlinks=False):
                raise WorktreeRemovalError("ambiguous legacy worker repository")
            candidate = Path(entry.path)
    if candidate is None or not stat.S_ISDIR((candidate / ".git").lstat().st_mode):
        raise WorktreeRemovalError("cannot identify legacy worker repository")
    return candidate


def _verified_lock(repo: Path, branch: str) -> os.stat_result:
    ws.bounded_git_env(repo)
    if ws.validate_repo_root(str(repo)) != repo or ws._branch_name_error(repo, branch):
        raise WorktreeRemovalError("invalid legacy repository or branch")
    lock = ws._repo_lock_path(repo).lstat()
    if not stat.S_ISREG(lock.st_mode):
        raise WorktreeRemovalError("missing original repository lock")
    return lock


def _verify_merge(repo: Path, branch: str, final: dict) -> None:
    def git(*args: str) -> list[str]:
        return ws._git_cmd(
            ["git", "--no-replace-objects", *args], cwd=str(repo),
            check=True, capture_output=True, text=True, timeout=5,
        ).stdout.rstrip("\n").splitlines()

    after = final["target_after"]
    ref = f"refs/heads/{branch}"
    commit = git("show", "-s", "--format=%P%n%T%n%(trailers:key=Orchestra-Operation,valueonly)", after)
    # A clone can carry the commit and branch. Require the local post-merge reset too.
    log = git("reflog", "show", "-2", "--format=%H %gs", ref)
    if (ws._inspect_branch_ref(repo, branch) != after
            or commit != [final["target_before"], final["expected_tree"], final["operation_id"]]
            or len(log) != 2 or log[0] != f"{after} reset: moving to {after}"
            or log[1].partition(" ")[0] != final["worker_head"]):
        raise WorktreeRemovalError("retained branch does not match the recorded merge")


def _spawn_delivery(session_id: str, scope: str, name: str, worktree: str,
                    branch: str, repo: Path) -> tuple[str, str, str]:
    from app import initial_deliveries as deliveries
    from app.events import MessageProvenance

    with db._conn() as connection:
        row = connection.execute(
            """SELECT d.*, s.task_id, s.created_at AS spawned, k.value AS intent
               FROM sessions s JOIN kv k ON k.key='spawn_intent:' || s.id
               JOIN initial_deliveries d ON d.session_id=s.id
               JOIN logs l ON l.id=d.user_log_id AND l.session_id=s.id
               WHERE s.id=? AND s.scope=? AND s.name=? AND s.branch=?
                 AND s.worktree_path=? AND s.cwd=s.worktree_path
                 AND s.spawn_repo_path='' AND s.spawn_git_common_dir=''
                 AND s.is_orchestrator=0 AND s.status!='archived'
                 AND d.scope=s.scope AND d.worker_name=s.name AND d.sender=s.parent_name
                 AND d.state='SUBMITTED' AND d.error_json IS NULL
                 AND l.type='user_message' AND l.content=d.message
                 AND l.origin=d.origin AND l.origin_detail=d.origin_detail
                 AND NOT EXISTS (SELECT 1 FROM initial_deliveries
                                 WHERE session_id=s.id AND delivery_id IS NOT d.delivery_id)
                 AND NOT EXISTS (SELECT 1 FROM sessions
                                 WHERE id!=s.id AND status!='archived' AND branch=s.branch)""",
            (session_id, scope, name, branch, worktree),
        ).fetchone()
    if (not row or row["schema_version"] != deliveries.SCHEMA_VERSION
            or not re.fullmatch(r"(?:V-)?[1-9][0-9]*", row["task_id"])
            or branch != ws._worker_branch(repo, name, row["task_id"])):
        raise WorktreeRemovalError("missing legacy worker assignment")

    # Derive the entire suffix from the independently discovered child. Never
    # extract a path from a message or accept a warning inside the raw task.
    note = cross_repo_note(scope, {"repo_path": str(repo), "git_common_dir": str(repo / ".git")})
    message = row["message"]
    task = message.removesuffix("\n\n" + note)
    delivery_id = deliveries._validate_delivery_id(row["delivery_id"])
    provenance = MessageProvenance("agent", (row["sender"],), subtype="initial_delivery", ref=delivery_id)
    if (not note or task == message or not task.strip()
            or sorted(json.loads(row["intent"], object_pairs_hook=list)) != [
                ("delivery_id", delivery_id), ("task_sha", deliveries._task_sha(task))]
            or provenance.to_storage() != (row["origin"], row["origin_detail"])
            or row["payload_hash"] != deliveries._payload_hash(
                session_id=session_id, worker_name=name, scope=scope, sender=row["sender"],
                message=message, provenance=provenance)):
        raise WorktreeRemovalError("inconsistent legacy worker delivery")
    return row["spawned"], row["created_at"], row["payload_hash"]


def _spawn_head(repo: Path, branch: str, spawned: str, delivered: str, lock: os.stat_result) -> str:
    """Require the local update-ref creation at spawn, followed only by commits."""
    start, end = (datetime.fromisoformat(value).timestamp() for value in (spawned, delivered))
    if start > end or lock.st_mtime > end or lock.st_uid != os.geteuid() or lock.st_nlink != 1:
        raise WorktreeRemovalError("inconsistent legacy repository lock")
    ref = Path("refs/heads") / branch
    loose = repo / ".git" / ref
    ws._check_removal_path(loose.parent)
    if ws._present(loose) and not stat.S_ISREG(loose.lstat().st_mode):
        raise WorktreeRemovalError("invalid legacy branch reference")
    head = b"0" * 40
    with workspace_directory(repo / ".git") as root, workspace_subdirectory(
        root, "logs" / ref.parent,
    ) as parent, open_regular(parent, ref.name) as history:
        for index, line in enumerate(history):
            record, _, action = line.rstrip(b"\n").partition(b"\t")
            old, new, actor = record.split(b" ", 2)
            epoch = int(actor.rsplit(b" ", 2)[1])
            if (old != head or not re.fullmatch(rb"[0-9a-f]{40}", new)
                    or (index == 0 and (action or not int(start) <= epoch <= int(end)))
                    or (index and not action.startswith((b"commit: ", b"commit (amend): ")))):
                raise WorktreeRemovalError("legacy branch creation or history mismatch")
            head = new
    actual = ws._git_cmd(
        ["git", "--no-replace-objects", "for-each-ref", "--format=%(objectname) %(objecttype) %(symref)", str(ref)],
        cwd=str(repo), check=True, capture_output=True, timeout=5,
    )
    if actual.stderr or actual.stdout != head + b" commit \n":
        raise WorktreeRemovalError("legacy worker branch changed")
    return head.decode("ascii")


def _python_cache(prefix: bytes, size: int) -> bool:
    """Recognize CPython module headers without unmarshalling untrusted code."""
    # CPython importlib._bootstrap_external records the release magic numbers.
    # 3.11 dropped nlocals from the serialized code object.
    magic = int.from_bytes(prefix[:2], "little")
    if (size < 80 or len(prefix) < 46 or (magic not in (3439, 3495, 3531) and prefix[:4] != MAGIC_NUMBER)
            or prefix[2:4] != b"\r\n" or int.from_bytes(prefix[4:8], "little") not in (0, 1, 3)
            or prefix[16] & 0x7f != ord("c") or prefix[17:29] != bytes(12)):
        return False
    code = 41 if magic == 3439 else 37
    length = int.from_bytes(prefix[code + 1:code + 5], "little")
    return (prefix[code] & 0x7f == ord("s") and 0 < length < size - code - 5
            and length % 2 == 0)


def verify_spawn_residue(repo: Path, head: str, root_fd: int, entries: list) -> None:
    """Only ignored Python bytecode and exact retained blobs may be lost."""
    def git(*args, **kwargs):
        result = ws._git_cmd(
            ["git", "--no-replace-objects", *args], cwd=str(repo),
            capture_output=True, check=True, timeout=5, **kwargs,
        )
        if result.stderr:
            raise WorktreeRemovalError("cannot verify retained branch contents")
        return result.stdout

    def tree_entry(path):
        return git("--literal-pathspecs", "ls-tree", "-z", head, "--", str(path))

    def verify_blob(path, tree, source):
        oid = git("hash-object", "--no-filters", "--stdin", stdin=source).strip()
        mode = b"100755" if os.fstat(source.fileno()).st_mode & stat.S_IXUSR else b"100644"
        if tree != mode + b" blob " + oid + b"\t" + os.fsencode(path) + b"\0":
            raise WorktreeRemovalError("modified legacy worker file")
        git("cat-file", "-e", oid.decode("ascii"))

    caches = []
    for directory, expected, children in entries:
        if not children and directory != Path("."):
            raise WorktreeRemovalError("unexpected empty directory in worker residue")
        with workspace_subdirectory(root_fd, directory) as fd:
            if not os.path.samestat(expected, os.fstat(fd)):
                raise WorktreeRemovalError("worker directory changed during inspection")
            for name, info in children.items():
                if stat.S_ISDIR(info.st_mode):
                    continue
                path = str(directory / name)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_uid != os.geteuid() or info.st_mode & 0o7000):
                    raise WorktreeRemovalError("unexpected file in legacy worker residue")
                with open_regular(fd, name) as source:
                    if not os.path.samestat(info, os.fstat(source.fileno())):
                        raise WorktreeRemovalError("worker file changed during inspection")
                    tree = tree_entry(path)
                    if not tree:
                        if (directory.name != "__pycache__" or not name.endswith(".pyc") or path.startswith(":")
                                or info.st_mode & 0o111 or not _python_cache(source.read(46), info.st_size)):
                            raise WorktreeRemovalError("unexpected untracked legacy worker file")
                        caches.append(path)
                        continue
                    verify_blob(path, tree, source)
    if not entries[0][2]:
        return
    if not caches:
        raise WorktreeRemovalError("missing Python cache in legacy worker residue")

    # check-ignore reads the primary checkout. Its applicable rule files must
    # exist with identical bytes in the worker tip, including nested overrides.
    with workspace_directory(repo) as root:
        parents = {parent for path in caches for parent in Path(path).parents}
        for parent in parents:
            rule = parent / ".gitignore"
            tree = tree_entry(rule)
            try:
                with workspace_subdirectory(root, parent) as fd, open_regular(fd, rule.name) as source:
                    verify_blob(rule, tree, source)
            except FileNotFoundError:
                if tree:
                    raise WorktreeRemovalError("missing worker ignore rules") from None
    paths = [os.fsencode(path) for path in caches]
    ignored = git("check-ignore", "-v", "-z", "--stdin", input=b"\0".join(paths) + b"\0")
    fields = ignored.split(b"\0")
    if len(fields) != 4 * len(paths) + 1 or fields[-1]:
        raise WorktreeRemovalError("unverified cache ignore rules")
    for index, path in enumerate(paths):
        source, _, pattern, matched = fields[index * 4:index * 4 + 4]
        if (matched != path or pattern.startswith(b"!") or not source
                or source.startswith((b"/", b".git/")) or Path(os.fsdecode(source)).name != ".gitignore"):
            raise WorktreeRemovalError("worker cache is not ignored by repository rules")


def legacy_removal_repo(session_id: str, scope: str, name: str, worktree: str,
                        branch: str) -> tuple[str, Callable[[], str | None]]:
    """Bind the proof before cleanup and check it again under the mutation lock."""
    def inspect():
        try:
            final = _merged_worker(session_id, scope, name, branch)
            repo = _direct_child(Path(scope), Path(worktree), name)
            lock = _verified_lock(repo, branch)
            if final is None:
                if all(ws._present(Path(scope) / part) for part in ("HEAD", "objects", "refs")):
                    raise WorktreeRemovalError("legacy scope may be a bare repository")
                delivery = _spawn_delivery(session_id, scope, name, worktree, branch, repo)
                head = _spawn_head(repo, branch, delivery[0], delivery[1], lock)
                ws._check_deregistered(repo, Path(worktree), branch)
                wt = Path(worktree).lstat()
                return repo, delivery, lock.st_dev, lock.st_ino, wt.st_dev, wt.st_ino, head
            _verify_merge(repo, branch, final)
            return repo, final, lock.st_dev, lock.st_ino, None
        except WorktreeRemovalError:
            raise
        except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, AttributeError,
                sqlite3.Error, subprocess.SubprocessError) as error:
            raise WorktreeRemovalError(f"cannot verify legacy worker ownership: {error}") from error

    proof = inspect()

    def recheck() -> str | None:
        if inspect() != proof:
            raise WorktreeRemovalError("legacy worker ownership changed before removal")
        return proof[-1]

    return str(proof[0]), recheck
