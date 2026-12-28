"""Worktree management — create and remove git worktrees for agent sessions."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import time
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal, NotRequired, TypedDict

if TYPE_CHECKING:
    # Только для аннотаций (строковые аннотации + from __future__ import annotations):
    # рантайм-импорт не нужен, объекты приходят готовыми от вызывающего. Так избегаем
    # циклической зависимости (pipeline ← workspace).
    from app.pipeline import Symlink, Worktree as WorktreeCfg

from app import forbidden_strings, private_folder, sparse_worktree

logger = logging.getLogger(__name__)

WORKTREE_ROOT = Path(__file__).parent.parent / "worktrees"
WORKFLOW_RUN_ROOT = Path(__file__).parent.parent / "data" / "workflow-runs"
_wip_deadline: ContextVar[float | None] = ContextVar("wip_deadline", default=None)


@contextmanager
def wip_git_budget():
    token = _wip_deadline.set(time.monotonic() + 20)
    try:
        yield
    finally:
        _wip_deadline.reset(token)


# Files copied into each new worktree so workers get project config without
# being on the main branch (CLAUDE.md = project rules, .env = secrets, .mcp.json = tools)
PROJECT_FILES = ("CLAUDE.md", ".worktreeinclude", ".mcp.json", ".env")


@dataclass
class Worktree:
    path: str
    branch: str
    branch_created: bool = False
    initial_head: str = ""


class MergeOutcome(TypedDict):
    ok: bool
    state: Literal["merged", "conflict", "failed", "partial"]
    commit_point: Literal["not_reached", "rolled_back", "target_committed", "unknown"]
    target_branch: str
    target_before: str
    target_after: str
    worker_branch: str
    worker_head: str
    conflicts: list[str]
    error: NotRequired[str]
    commits_merged: NotRequired[int]
    branch: NotRequired[str]
    merged_commits: NotRequired[dict[str, list[dict]]]


def _slugify(s: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]", "-", s).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug.lower()[:80]


_TASK_ID_RE = re.compile(r"^([A-Z]{1,5})-(\d+)$", re.IGNORECASE)
_TASK_ID_BARE = re.compile(r"^(\d+)$")


def _normalize_task_id(task_id: str) -> str:
    tid = task_id.strip().lstrip("#")
    m = _TASK_ID_RE.match(tid)
    if m:
        n = int(m.group(2))
        if n < 1:
            raise ValueError(f"Invalid task_id '{task_id}': number must be >= 1")
        return f"V-{n}" if m.group(1).upper() == "V" else str(n)
    m = _TASK_ID_BARE.match(tid)
    if m:
        n = int(m.group(1))
        if n < 1:
            raise ValueError(f"Invalid task_id '{task_id}': number must be >= 1")
        return str(n)
    raise ValueError(f"Invalid task_id '{task_id}': expected number, #N, or PREFIX-N (legacy)")


def _within(child: Path, *roots: Path) -> bool:
    """True, если резолвнутый ``child`` лежит внутри одного из ``roots`` (или равен).

    Защита от symlink-побега: строковый валидатор (:class:`Symlink`/``copies``) ловит
    abs/``..`` в спеке, но если сам ``repo/docs_work`` — симлинк наружу, путь после
    ``resolve()`` уйдёт за границу. Здесь проверяем уже резолвнутый реальный путь.
    """
    rc = child.resolve()
    for root in roots:
        rr = root.resolve()
        if rc == rr or rr in rc.parents:
            return True
    return False


def _resolve_src(repo: Path, rel: str) -> Path | None:
    """Резолв source: ``repo/rel`` → fallback ``repo.parent/rel``. None если нет/побег.

    Возвращает существующий путь, лежащий внутри ``repo`` или ``repo.parent``.
    Симлинк, уводящий за обе границы, отбрасывается (containment по resolve()).
    """
    for base in (repo, repo.parent):
        cand = base / rel
        if cand.exists() and _within(cand, repo, repo.parent):
            return cand
    return None


def _is_dotenv_path(path: Path) -> bool:
    return any(part.lower() == ".env" for part in path.parts)


def _is_dotenv_source(repo: Path, source: Path) -> bool:
    resolved = source.resolve()
    if _is_dotenv_path(resolved):
        return True
    for root in (repo, repo.parent):
        dotenv = root / ".env"
        if dotenv.is_symlink() and dotenv.exists() and dotenv.resolve() == resolved:
            return True
    return False


def _apply_symlink(repo: Path, wt_path: Path, sl: "Symlink", *, include_dotenv: bool = True) -> bool:
    """Создать симлинк ``wt_path/sl.target`` → source внутри/рядом с repo.

    source резолвится как ``repo/sl.source`` с fallback ``repo.parent/sl.source``
    (та же логика, что у copies: docs_work лежит в основном репо, gitignored).
    Несуществующий source → warning + пропуск (worktree не падает, как у copies).
    Пути sl.source/sl.target уже провалидированы pydantic (:class:`Symlink`);
    дополнительно проверяем resolved-containment (symlink-побег).
    """
    if not include_dotenv and (_is_dotenv_path(Path(sl.source)) or _is_dotenv_path(Path(sl.target))):
        return False
    src = _resolve_src(repo, sl.source)
    if src is None:
        logger.warning("symlink source '%s' not found/escapes (repo=%s) — skipped", sl.source, repo)
        return False
    if not include_dotenv and _is_dotenv_source(repo, src):
        return False
    target = wt_path / sl.target
    if not _within(target.parent, wt_path):
        raise ValueError(f"symlink target '{sl.target}' escapes worktree")
    os.symlink(str(src), str(target))
    return True


class WorktreeRemovalError(RuntimeError):
    """The checkout cannot be identified or removed safely."""


def _git_env() -> dict[str, str]:
    # A caller may itself be running in a Git hook. Its repository, index,
    # object store and injected configuration must never select our checkout.
    return {
        key: value for key, value in os.environ.items()
        if not key.startswith("GIT_") or key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))
        or key in {"GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"}
        or (key == "GIT_CONFIG_GLOBAL" and value == os.devnull)
    }


def _linked_admin(root: Path) -> Path:
    """Check both directions of the gitfile link, including relative gitdirs."""
    marker = root / ".git"
    raw = os.fsdecode(marker.read_bytes()).rstrip("\r\n")
    if not raw.startswith("gitdir: "):
        raise WorktreeRemovalError(f"invalid .git file at {root}")
    target = root / raw.removeprefix("gitdir: ")
    admin = target.resolve(strict=True)
    if admin != Path(os.path.abspath(target)):
        raise WorktreeRemovalError(f"symlinked gitdir for {root}")
    if admin.parent.name != "worktrees" or admin.parent.parent.name != ".git":
        raise WorktreeRemovalError(
            f"separate gitfile repositories and external Git directories are not supported: {root}"
        )
    for name, expected in (("gitdir", marker), ("commondir", admin.parent.parent)):
        pointer = admin / name
        if not stat.S_ISREG(pointer.lstat().st_mode):
            raise WorktreeRemovalError(f"invalid worktree {name} at {admin}")
        target = os.fsdecode(pointer.read_bytes()).rstrip("\r\n")
        if (admin / target).resolve(strict=True) != expected:
            raise WorktreeRemovalError(f"worktree {name} mismatch for {root}")
    return admin


def bounded_git_env(path: str | Path) -> dict[str, str]:
    """Require a checkout here and keep Git here even if the marker disappears."""
    if not path:
        raise WorktreeRemovalError("missing worktree path for .git")
    try:
        root = Path(path).absolute()
        if root.is_symlink() or root.resolve(strict=True) != root:
            raise WorktreeRemovalError(f"symlink or ambiguous path to .git at {root}")
        mode = (root / ".git").lstat().st_mode
        if stat.S_ISREG(mode):
            _linked_admin(root)
        elif not stat.S_ISDIR(mode):
            raise WorktreeRemovalError(f"invalid or symlinked .git at {root}")
    except WorktreeRemovalError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise WorktreeRemovalError(f"missing or invalid .git at {path}: {error}") from error
    if os.pathsep in str(root.parent):
        raise WorktreeRemovalError(f"cannot bound Git discovery at {root}")
    return {**_git_env(), "GIT_CEILING_DIRECTORIES": str(root.parent)}


def _git_cmd(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run command as agent user if ORCHESTRA_AGENT_UID is set (cap_drop=ALL workaround)."""
    deadline = _wip_deadline.get()
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("WIP inspection deadline exceeded")
        kwargs["timeout"] = min(5, remaining, kwargs.get("timeout", 5))
    if args[0] == "git" and "env" not in kwargs:
        path = args[2] if args[1] == "-C" else kwargs["cwd"]
        try:
            kwargs["env"] = bounded_git_env(path)
        except WorktreeRemovalError as error:
            if kwargs.get("text"):
                return subprocess.CompletedProcess(args, 128, "", str(error))
            return subprocess.CompletedProcess(args, 128, b"", os.fsencode(str(error)))
    agent_uid = os.environ.get("ORCHESTRA_AGENT_UID")
    if agent_uid:
        import shutil as _sh
        gosu = _sh.which("gosu")
        if gosu:
            args = [gosu, agent_uid] + args
    if kwargs.get("text") and "errors" not in kwargs:
        # git truncates long diffstat paths by bytes: `git merge --squash` in seedon
        # (24.09.2026) printed "...\x80…" after cutting a Cyrillic name mid-character,
        # and strict decoding raised AFTER the squash was staged — the merge became UNKNOWN.
        kwargs["encoding"] = kwargs.get("encoding") or "utf-8"
        kwargs["errors"] = "replace"
    return subprocess.run(args, **kwargs)


def _worktree_status(path: str | Path, *, nul: bool = False) -> subprocess.CompletedProcess:
    """One clean-check contract for WIP, merge, branch switch and recovery."""
    args = ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"]
    if nul:
        args.append("-z")
    result = _git_cmd(args, cwd=str(path), capture_output=True, text=True)
    if result.returncode != 0:
        return result
    if result.stderr.strip():
        # Git can exit successfully after skipping unreadable directories.
        result.returncode = 128
        return result

    result.stdout = private_folder.filter_worktree_status(path, result.stdout, nul=nul)
    return result


def _merge_conflict_result(branch: str, conflicts: list[str]) -> dict[str, object]:
    shown = ", ".join(conflicts[:10])
    if len(conflicts) > 10:
        shown += f" … and {len(conflicts) - 10} more"
    return {
        "ok": False,
        "state": "conflict",
        "conflicts": conflicts,
        "error": f"merge conflict in {len(conflicts)} file(s): {shown}",
        "branch": branch,
    }


def _conflict_paths(cwd: str) -> list[str]:
    result = _git_cmd(
        ["git", "diff", "--name-only", "--diff-filter=U", "-z"],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    return [path for path in result.stdout.split("\0") if path]


def _git_blob(repo: str, revision: str, path: str) -> bytes | None:
    result = _git_cmd(
        ["git", "show", f"{revision}:{path}"], cwd=repo, capture_output=True,
    )
    return result.stdout if result.returncode == 0 else None


def _appended_lines_union(base: bytes | None, ours: bytes | None, theirs: bytes | None) -> bytes | None:
    if base is None or ours is None or theirs is None:
        return None
    base_lines = base.splitlines(keepends=True)
    ours_lines = ours.splitlines(keepends=True)
    theirs_lines = theirs.splitlines(keepends=True)
    if ours_lines[:len(base_lines)] != base_lines or theirs_lines[:len(base_lines)] != base_lines:
        return None

    merged = list(base_lines)
    seen = set(base_lines)
    for line in (*ours_lines[len(base_lines):], *theirs_lines[len(base_lines):]):
        if line not in seen:
            merged.append(line)
            seen.add(line)
    return b"".join(merged)


def _gitignore_append_union(repo: str, base_ref: str, ours_ref: str, theirs_ref: str) -> bytes | None:
    return _appended_lines_union(
        _git_blob(repo, base_ref, ".gitignore"),
        _git_blob(repo, ours_ref, ".gitignore"),
        _git_blob(repo, theirs_ref, ".gitignore"),
    )


def _tree_with_gitignore(repo: str, tree_oid: str, content: bytes) -> str | None:
    blob = _git_cmd(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo,
        input=content, capture_output=True,
    )
    if blob.returncode != 0:
        return None
    entry = _git_cmd(
        ["git", "ls-tree", tree_oid, "--", ".gitignore"], cwd=repo,
        capture_output=True, text=True,
    )
    mode = entry.stdout.split(" ", 1)[0] if entry.returncode == 0 and entry.stdout else "100644"
    git_dir = _git_cmd(
        ["git", "rev-parse", "--git-common-dir"], cwd=repo,
        capture_output=True, text=True,
    )
    index_dir = repo
    if git_dir.returncode == 0 and git_dir.stdout.strip():
        resolved_git_dir = Path(git_dir.stdout.strip())
        if not resolved_git_dir.is_absolute():
            resolved_git_dir = (Path(repo) / resolved_git_dir).resolve()
        if resolved_git_dir.is_dir():
            index_dir = str(resolved_git_dir)
    fd, index_path = tempfile.mkstemp(prefix="orchestra-merge-index-", dir=index_dir)
    os.close(fd)
    os.unlink(index_path)  # read-tree needs either a valid index or an absent file.
    try:
        env = bounded_git_env(repo)
        env["GIT_INDEX_FILE"] = index_path
        read = _git_cmd(["git", "read-tree", tree_oid], cwd=repo, env=env, capture_output=True)
        if read.returncode != 0:
            return None
        update = _git_cmd(
            [
                "git", "update-index", "--add", "--cacheinfo",
                f"{mode},{blob.stdout.decode().strip()},.gitignore",
            ],
            cwd=repo, env=env, capture_output=True,
        )
        if update.returncode != 0:
            return None
        written = _git_cmd(["git", "write-tree"], cwd=repo, env=env, capture_output=True, text=True)
        return written.stdout.strip() if written.returncode == 0 else None
    finally:
        Path(index_path).unlink(missing_ok=True)


def _repo_lock_path(repo: str | Path) -> Path:
    """Stable cross-process lock identity for one Git common directory."""
    repo_path = Path(repo).resolve()
    common = _git_cmd(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(repo_path), capture_output=True, text=True,
    )
    if common.returncode != 0:
        detail = common.stderr.strip() or common.stdout.strip() or f"exit {common.returncode}"
        raise RuntimeError(f"cannot resolve git common dir for {repo_path}: {detail}")
    common_dir = Path(common.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = repo_path / common_dir
    common_dir = common_dir.resolve()
    digest = hashlib.sha256(os.fsencode(str(common_dir))).hexdigest()[:24]
    return common_dir / f"orchestra-repo-{digest}.lock"


@contextmanager
def repo_mutation_lock(repo: str | Path, *, require_existing: bool = False):
    """Serialize one standalone Git mutation for a repository across processes.

    Mutation helpers already acquire this lock. Callers must not wrap those helpers,
    because a second descriptor can block on the caller's own ``flock``.
    """
    lock_path = _repo_lock_path(repo)
    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    if not require_existing:
        flags |= os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    with os.fdopen(fd, "a+") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _inspect_branch_ref(repo: Path, branch: str) -> str | None:
    ref = f"refs/heads/{branch}"
    exists = _git_cmd(
        ["git", "show-ref", "--verify", "--quiet", ref],
        cwd=str(repo), capture_output=True, text=True,
    )
    if exists.returncode == 0:
        current = _git_cmd(
            ["git", "rev-parse", ref], cwd=str(repo), capture_output=True, text=True,
        )
        if current.returncode != 0:
            detail = current.stderr.strip() or current.stdout.strip()
            raise RuntimeError(f"cannot resolve branch '{branch}': {detail}")
        return current.stdout.strip()
    if exists.returncode != 1:
        detail = exists.stderr.strip() or exists.stdout.strip() or f"exit {exists.returncode}"
        raise RuntimeError(f"cannot inspect branch '{branch}': {detail}")
    return None


def _branch_worktree_path(repo: str, branch: str) -> Path | None:
    """Return the checkout that owns ``branch`` according to Git's worktree registry."""
    listed = _git_cmd(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo, capture_output=True, text=True,
    )
    if listed.returncode != 0:
        detail = listed.stderr.strip() or listed.stdout.strip()
        raise RuntimeError(f"cannot list repository worktrees: {detail}")

    wanted = f"refs/heads/{branch}"
    for record in listed.stdout.strip().split("\n\n"):
        path: Path | None = None
        branch_ref: str | None = None
        prunable: str | None = None
        for line in record.splitlines():
            if line.startswith("worktree "):
                path = Path(line.removeprefix("worktree ")).resolve()
            elif line.startswith("branch "):
                branch_ref = line.removeprefix("branch ")
            elif line == "prunable" or line.startswith("prunable "):
                prunable = line.removeprefix("prunable").strip()
        if branch_ref != wanted:
            continue
        if path is None:
            raise RuntimeError(f"target branch '{branch}' has no worktree path")
        if prunable is not None or not path.is_dir():
            detail = prunable or "checkout path does not exist"
            raise RuntimeError(
                f"target branch '{branch}' belongs to prunable worktree "
                f"'{path}': {detail}"
            )
        return path
    return None


def _resolve_commit_oid(repo: Path, ref: str) -> str:
    start = _git_cmd(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=str(repo), capture_output=True, text=True,
    )
    if start.returncode != 0:
        detail = start.stderr.strip() or start.stdout.strip() or f"exit {start.returncode}"
        raise RuntimeError(f"cannot resolve branch start '{ref}': {detail}")
    return start.stdout.strip()


def repo_root(path: str) -> str:
    """Repository that owns ``path``, asked of Git — never guessed from the directory layout.

    One scope can hold several independent repositories (seedon keeps `site/` and `infra/`
    inside the project directory, each with its own origin), so "same directory tree" and
    "same repository" are different questions (#67, #69).
    """
    return str(_resolve_repo(path, path, discover=True))


def _create_branch_ref(repo: Path, branch: str, initial_oid: str) -> None:
    created = _git_cmd(
        ["git", "update-ref", f"refs/heads/{branch}", initial_oid, ""],
        cwd=str(repo), capture_output=True, text=True, umask=0o077,
    )
    if created.returncode != 0:
        detail = created.stderr.strip() or created.stdout.strip() or f"exit {created.returncode}"
        raise RuntimeError(f"cannot create branch '{branch}': {detail}")


def _registered_paths(repo: Path, *, unused_branch: str = "") -> list[Path]:
    listed = _git_cmd(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=str(repo), capture_output=True, text=True, errors="surrogateescape",
    )
    if listed.returncode or listed.stderr.strip():
        detail = listed.stderr.strip() or f"exit {listed.returncode}"
        raise WorktreeRemovalError(f"cannot inspect worktree registry: {detail}")
    fields = listed.stdout.split("\0")
    if unused_branch and f"branch refs/heads/{unused_branch}" in fields:
        raise WorktreeRemovalError(f"worker branch already checked out: {unused_branch}")
    paths = [
        Path(field.removeprefix("worktree "))
        for field in fields if field.startswith("worktree ")
    ]
    if not paths or paths[0] != repo or any(not path.is_absolute() for path in paths):
        raise WorktreeRemovalError(f"invalid worktree registry for {repo}")
    return paths


def _worktree_registered(repo: Path, worktree: Path) -> bool:
    wanted = worktree.resolve()
    return any(path.resolve() == wanted for path in _registered_paths(repo))


def validate_repo_root(repo_path: str) -> Path:
    """Return the primary Git root for a primary checkout or a linked worktree."""
    repo = Path(repo_path).resolve()
    if not repo.is_dir():
        raise ValueError(f"repo_path does not exist: {repo_path}")

    marker = repo / ".git"
    if marker.is_symlink():
        raise ValueError(f"repo_path must be a primary Git root; external Git directories are not supported: {repo}")
    # Keep Git's diagnostics for a bare repo or a nested source directory.
    # Only these two diagnostic probes may discover a containing checkout.
    diagnostic = {} if marker.exists() else {"env": _git_env()}
    bare_check = _git_cmd(
        ["git", "rev-parse", "--is-bare-repository"],
        cwd=str(repo), capture_output=True, text=True, **diagnostic,
    )
    if bare_check.returncode != 0:
        # Git exits 128 both for "not a repository" and for "refuses to work here"
        # (dubious ownership, unreadable .git). Asserting the first one hides the
        # second and sends the caller chasing branches that exist.
        detail = bare_check.stderr.strip() or bare_check.stdout.strip() or f"exit {bare_check.returncode}"
        raise ValueError(f"git cannot read repo_path {repo_path}: {detail}")
    if bare_check.stdout.strip() == "true":
        raise ValueError(
            f"repo_path is a bare Git repository; a primary working tree is required: {repo_path}"
        )

    top_check = _git_cmd(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(repo), capture_output=True, text=True, **diagnostic,
    )
    if top_check.returncode != 0:
        detail = top_check.stderr.strip() or top_check.stdout.strip() or f"exit {top_check.returncode}"
        raise ValueError(f"git cannot read the working tree at {repo_path}: {detail}")
    discovered_root = Path(top_check.stdout.strip()).resolve()
    if discovered_root != repo:
        raise ValueError(
            f"repo_path must be the Git repository root: {repo_path} "
            f"(discovered root: {discovered_root})"
        )

    expected_common = repo / ".git"
    common_check = _git_cmd(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(repo), capture_output=True, text=True,
    )
    if common_check.returncode != 0:
        detail = common_check.stderr.strip() or common_check.stdout.strip() or f"exit {common_check.returncode}"
        raise ValueError(f"git cannot read the git dir at {repo_path}: {detail}")
    common_dir = Path(common_check.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = repo / common_dir
    if expected_common.is_dir() and not expected_common.is_symlink():
        if common_dir.resolve() == expected_common.resolve():
            return repo
    elif expected_common.is_file() and not expected_common.is_symlink():
        primary = common_dir.parent
        primary_git = primary / ".git"
        worktree_git_check = _git_cmd(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(repo), capture_output=True, text=True,
        )
        worktree_git_dir = Path(worktree_git_check.stdout.strip())
        if not worktree_git_dir.is_absolute():
            worktree_git_dir = repo / worktree_git_dir
        try:
            worktree_git_dir.resolve().relative_to((common_dir / "worktrees").resolve())
            linked_gitfile = worktree_git_check.returncode == 0
        except ValueError:
            linked_gitfile = False
        primary_top = _git_cmd(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(primary), capture_output=True, text=True,
        )
        if (
            linked_gitfile
            and primary.is_dir()
            and primary_git.is_dir()
            and not primary_git.is_symlink()
            and common_dir.resolve() == primary_git.resolve()
            and primary_top.returncode == 0
            and Path(primary_top.stdout.strip()).resolve() == primary.resolve()
        ):
            try:
                paths = _registered_paths(primary.resolve())
            except WorktreeRemovalError as error:
                raise ValueError(str(error)) from error
            if paths.count(repo) == 1:
                return primary.resolve()
    raise ValueError(
        "repo_path must be a primary Git root or a linked worktree backed by its .git directory; "
        f"separate gitfile repositories and external Git directories are not supported: {repo_path}"
    )


def resolve_worktree_context(repo_path: str) -> tuple[Path, str]:
    """Resolve a checkout to its primary root and pinned HEAD."""
    source = Path(repo_path).expanduser().resolve()
    primary = validate_repo_root(str(source))
    top = _git_cmd(
        ["git", "rev-parse", "--show-toplevel"], cwd=str(source),
        capture_output=True, text=True,
    )
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != source:
        detail = top.stderr.strip() or top.stdout.strip()
        raise ValueError(f"repo_path must be a Git working tree root: {repo_path}: {detail}")
    head = _git_cmd(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=str(source),
        capture_output=True, text=True,
    )
    if head.returncode != 0:
        detail = head.stderr.strip() or head.stdout.strip()
        raise ValueError(f"cannot resolve repo_path HEAD at {repo_path}: {detail}")
    return primary, head.stdout.strip()


def resolve_base_branch(repo_path: str, requested: str = "") -> str:
    """Return a verified local base branch without consulting the current checkout."""
    try:
        bounded_git_env(repo_path)
    except WorktreeRemovalError as error:
        raise ValueError(str(error)) from error
    repo = _resolve_repo(repo_path, repo_path)
    branch = requested.strip()
    if branch.startswith("refs/heads/"):
        branch = branch.removeprefix("refs/heads/")
    elif branch.startswith("refs/"):
        raise ValueError(f"base branch must be a local branch, got '{requested}'")

    if branch:
        if _branch_name_error(repo, branch) or _inspect_branch_ref(repo, branch) is None:
            raise ValueError(f"local base branch '{branch}' does not exist in {repo}")
        return branch

    remote_heads = _git_cmd(
        ["git", "for-each-ref", "--format=%(refname)%09%(symref)", "refs/remotes"],
        cwd=str(repo), capture_output=True, text=True,
    )
    symbolic_targets: set[str] = set()
    if remote_heads.returncode == 0:
        for line in remote_heads.stdout.splitlines():
            refname, _, symref = line.partition("\t")
            if not refname.endswith("/HEAD") or not symref:
                continue
            prefix = refname.removesuffix("HEAD")
            if symref.startswith(prefix):
                symbolic_targets.add(symref.removeprefix(prefix))
    if symbolic_targets:
        if len(symbolic_targets) != 1:
            raise ValueError(
                "repository has conflicting symbolic remote HEAD branches; "
                "pass base_branch explicitly"
            )
        remote_branch = symbolic_targets.pop()
        if _inspect_branch_ref(repo, remote_branch) is None:
            raise ValueError(
                f"symbolic remote HEAD points to '{remote_branch}', but no matching "
                "local branch exists; pass base_branch explicitly"
            )
        return remote_branch

    well_known = []
    for candidate in ("main", "master"):
        if _inspect_branch_ref(repo, candidate) is not None:
            well_known.append(candidate)
    if len(well_known) == 1:
        return well_known[0]
    detail = "both main and master exist" if well_known else "no main or master branch exists"
    raise ValueError(f"cannot resolve repository mainline: {detail}; pass base_branch explicitly")


def _copy_file(src: Path, dst: Path) -> None:
    """Copy through the agent-user command path and fail loudly on errors."""
    result = _git_cmd(
        ["cp", "-p", str(src), str(dst)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise OSError(f"copy {src} -> {dst} failed: {detail}")


# Injected / machine-local artifacts that must never dirty the tree or block merge_worker:
# `.claude/` (injected skills+settings), and Codex session metadata written by codex_review
# (`codex_sessions.json` = thread UUIDs, `*.round` = per-round temp before append).
# AGENTS.md is mirrored from CLAUDE.md for codex workers (see create_worktree). Exclude so
# it doesn't dirty the tree / block merge. info/exclude only affects UNTRACKED files, so a
# repo that tracks its own AGENTS.md is unaffected (and we never overwrite an existing one).
_WORKTREE_EXCLUDES = (
    ".claude/", ".codex/", "codex_sessions.json", "*.round", "AGENTS.md", private_folder.EXCLUDE_PATTERN,
)


def tracked_paths(worktree_path: str | Path, rels: list[str]) -> set[str]:
    """Which of ``rels`` (worktree-relative file paths) are in this repo's index.

    Everything Orchestra writes into a worker's worktree must ask this first: ignore rules
    (`.gitignore`, `info/exclude`) do NOT apply to tracked files, so writing over one dirties
    the worker's tree permanently and blocks every merge — the worker cannot clean up work
    it never did. Git failing to answer is raised, not guessed: the caller decides.
    """
    if not rels:
        return set()
    result = _git_cmd(
        ["git", "-C", str(worktree_path), "ls-files", "-z", "--", *rels],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"git ls-files failed in {worktree_path}: {detail}")
    return {p for p in result.stdout.split("\0") if p}


def _source_agents_symlinks_to_claude(
    wt: Path, source_repo: str | Path | None = None,
) -> bool:
    """True when the main repository maintains AGENTS.md as a symlink to CLAUDE.md."""
    repo_root: Path | None = Path(source_repo) if source_repo is not None else None
    if repo_root is None:
        res = _git_cmd(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(wt), capture_output=True, text=True,
        )
        if res.returncode != 0:
            return False
        raw_common = res.stdout.strip()
        if not raw_common:
            return False
        common = Path(raw_common)
        if not common.is_absolute():
            common = (wt / common).resolve()
        else:
            common = common.resolve()
        if common.name != ".git":
            return False
        repo_root = common.parent
    try:
        if repo_root.resolve() == wt.resolve():
            return False
        src_agents = repo_root / "AGENTS.md"
        src_claude = repo_root / "CLAUDE.md"
        if not src_agents.is_symlink() or not src_claude.is_file():
            return False
        return src_agents.resolve() == src_claude.resolve()
    except OSError:
        return False


def sync_agents_md(worktree_path: str, *, source_repo: str | Path | None = None) -> bool:
    """Mirror CLAUDE.md → AGENTS.md: Codex CLI reads project instructions from AGENTS.md only.

    Re-runs on every backend (re)connect, not just at worktree creation — a long-lived worker
    would otherwise keep the CLAUDE.md snapshot from the day it was spawned.
    A git-TRACKED AGENTS.md belongs to the repo (Orchestra is public — a third-party project
    may ship one) → left alone. When the main repository maintains an ignored symlink
    ``AGENTS.md -> CLAUDE.md`` (e.g. Seedon hygiene contract), mirror it as a relative
    symlink ``AGENTS.md -> CLAUDE.md`` rather than a dereferenced regular-file copy.
    mtime is useless here (the copy is always newer), compare bytes for regular-file mirrors.
    """
    wt = Path(worktree_path)
    claude_md = wt / "CLAUDE.md"
    agents_md = wt / "AGENTS.md"
    if not claude_md.is_file():
        return False
    # Native Claude imports the canonical AGENTS.md. Mirroring this adapter back
    # into its own target would replace the rules with a circular import.
    if re.search(r"(?m)^@(?:\./)?AGENTS\.md\s*$", claude_md.read_text()):
        if not agents_md.is_file():
            raise RuntimeError(f"CLAUDE.md imports missing AGENTS.md in {wt}")
        return False
    try:
        tracked = tracked_paths(wt, ["AGENTS.md"])
    except RuntimeError as exc:
        # Git failing (not a repo, ownership, broken worktree) proves nothing about the
        # file — don't overwrite on a guess. A stale mirror is survivable; a clobbered
        # repo file is not.
        logger.warning(f"{exc} — AGENTS.md mirror skipped")
        return False
    if tracked:
        logger.info(f"AGENTS.md is tracked by the repo at {wt} — mirror skipped")
        return False
    if agents_md.is_symlink():
        try:
            same_target = agents_md.resolve() == claude_md.resolve()
        except OSError:
            same_target = False
        if same_target:
            _exclude_worktree_artifacts(wt)
        else:
            logger.warning(
                f"AGENTS.md in {wt} is a symlink — mirror skipped (copy would clobber its target)"
            )
        return False
    # Old worktrees predate AGENTS.md joining the exclude list — do this even when the mirror is
    # already current, otherwise it keeps showing up as untracked junk and can block merge.
    _exclude_worktree_artifacts(wt)
    want_symlink = _source_agents_symlinks_to_claude(wt, source_repo=source_repo)
    if not want_symlink and agents_md.exists() and agents_md.read_bytes() == claude_md.read_bytes():
        return False
    # Write via tmp + mv: a half-written mirror is exactly the silent truncation this whole
    # change exists to prevent. mv through _git_cmd for the same agent-user path as cp.
    # The tmp name is unique per call — a fixed one could hit an existing file (or symlink) in a
    # third-party repo, and two concurrent syncs would write into the same inode.
    tmp = wt / f".AGENTS.md.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        if want_symlink:
            linked = _git_cmd(["ln", "-s", "CLAUDE.md", str(tmp)], capture_output=True, text=True)
            if linked.returncode != 0:
                detail = linked.stderr.strip() or linked.stdout.strip() or f"exit {linked.returncode}"
                raise OSError(f"symlink CLAUDE.md -> AGENTS.md failed: {detail}")
        else:
            _copy_file(claude_md, tmp)
        moved = _git_cmd(["mv", "-f", str(tmp), str(agents_md)], capture_output=True, text=True)
        if moved.returncode != 0:
            detail = moved.stderr.strip() or moved.stdout.strip() or f"exit {moved.returncode}"
            raise OSError(f"mirror CLAUDE.md -> AGENTS.md failed: {detail}")
    finally:
        if tmp.is_symlink() or tmp.exists():
            _git_cmd(["rm", "-f", str(tmp)], capture_output=True, text=True)
    return True


def _exclude_worktree_artifacts(
    wt_path: Path, extra: list[str] | None = None, only: tuple[str, ...] | None = None,
) -> None:
    """Ignore injected/machine-local artifacts via `info/exclude` — untracked, never committed,
    so they can't dirty the tree or block merge_worker. Idempotent. External repos that don't
    already ignore these would otherwise leave them as untracked files.

    `extra` = paths this spawn actually planted (copies/symlinks from the manifest, e.g. `.env`),
    anchored to the repo root so they don't shadow same-named files deeper in the tree. Only
    untracked ones get here — see `tracked_paths`.

    `only` narrows the default set to the patterns the caller actually needs. Skill injection
    now also runs in an agent's plain cwd — a repository the user works in by hand — where
    adding ignore rules for artifacts we did not plant (`AGENTS.md`, `codex_sessions.json`)
    would be an unmandated side effect in someone else's repo.

    Git reads `info/exclude` from the COMMON git dir (`--git-common-dir`), not the
    per-worktree dir — a per-worktree `info/exclude` is silently ignored.
    """
    gd = _git_cmd(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(wt_path), capture_output=True, text=True,
    )
    if gd.returncode != 0:
        logger.warning(f"could not locate git-common-dir for {wt_path}: {gd.stderr.strip()}")
        return
    git_dir = Path(gd.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = (wt_path / git_dir).resolve()
    from app.worktree_dirs import workspace_directory

    exclude = git_dir / "info" / "exclude"
    with workspace_directory(exclude.parent, create=True, repair=True):
        pass
    existing = exclude.read_text() if exclude.exists() else ""
    have = {line.strip() for line in existing.splitlines()}
    patterns = list(only if only is not None else _WORKTREE_EXCLUDES) + [f"/{p}" for p in (extra or [])]
    missing = [p for p in patterns if p not in have]
    if not missing:
        return
    with exclude.open("a") as f:
        if existing and not existing.endswith("\n"):
            f.write("\n")
        f.write("".join(f"{p}\n" for p in missing))


def _enter_sparse_or_full(repo: Path, wt_path: Path, rule, task_id: str, ref: str) -> None:
    """Populate a `--no-checkout` worktree through the sparse rule. A failure to set the rule up
    must not block the spawn: fall back to a full copy and say so."""
    patterns = sparse_worktree.build_patterns(rule, task_id, _git_cmd, repo, ref)
    git = partial(_git_cmd, umask=0o077)
    error = sparse_worktree.apply_patterns(wt_path, patterns, git)
    if error:
        logger.warning("sparse checkout rule not applied to %s, using a full copy: %s", wt_path, error)
        git(["git", "sparse-checkout", "disable"], cwd=str(wt_path),
            capture_output=True, text=True)
    filled = git(["git", "reset", "-q", "--hard", "HEAD"], cwd=str(wt_path),
                 capture_output=True, text=True)
    if filled.returncode != 0:
        raise RuntimeError(
            f"git checkout of new worktree failed: {filled.stderr.strip() or filled.stdout.strip()}")


def _worker_branch(repo: Path, name: str, task_id: str) -> str:
    if task_id:
        return f"task-{_normalize_task_id(task_id)}/{name}"
    return f"feat/{_slugify(str(repo))}/{name}"


class WorktreeLayoutConflict(ValueError):
    """Missing layout proven before allocating any spawn resources."""


def _layout_tree_entries(repo: Path, oid: str, *paths: str) -> dict[str, str]:
    """Read Git entry types without descending into KB, task or private data."""
    tree = _git_cmd(
        ["git", "ls-tree", "-z", oid, "--", *paths],
        cwd=str(repo), capture_output=True, text=True, errors="surrogateescape",
    )
    if tree.returncode != 0:
        raise RuntimeError("cannot inspect spawn source layout")
    entries = {}
    for record in tree.stdout.split("\0"):
        if record:
            metadata, path = record.split("\t", 1)
            entries[path] = metadata.split()[1]
    return entries


def preflight_worktree_layout(
    repo_path: str, name: str, task_id: str, base_branch: str, *, allocating_task: bool, scope: str = "",
) -> None:
    """Reject definite layout conflicts without preparing or migrating a worktree."""
    from app.orchestra_layout import (
        LayoutMigrationError, _CORE_PIPELINE_MARKER, _LEGACY_LAYOUT_ROOTS, has_effective_layout,
    )
    from app.prompting import _nested_kb_scope

    repo = Path(repo_path)
    if has_effective_layout(repo):
        # Current bases may migrate historical branches or supply an ignored layout.
        return

    branch = base_branch
    oid = None
    if not allocating_task:
        worker = _worker_branch(repo, name, task_id)
        oid = _inspect_branch_ref(repo, worker)
        if oid:
            branch = worker
    if not oid:
        # Match create_worktree even when a tag has the same short name.
        oid = _resolve_commit_oid(repo, f"refs/heads/{base_branch}")

    # Include the root itself for a file/link, and its immediate entries for a tree.
    entries = _layout_tree_entries(
        repo, oid, ".orchestra", ".orchestra/", *map(str, _LEGACY_LAYOUT_ROOTS),
    )
    if entries.get(".orchestra/layout.json") == "blob":
        return
    if private_folder.has_worker_memory_project_state(repo):
        error = LayoutMigrationError(
            "ORCHESTRA_LAYOUT_MISSING", repo, ".orchestra/layout.json is missing",
        )
        raise WorktreeLayoutConflict(str(error)) from error

    if entries.get(".orchestra/pipelines") == "tree" and _layout_tree_entries(
        repo, oid, str(_CORE_PIPELINE_MARKER),
    ):
        # Public core may have a gitignored layout. Check ignore rules in the actual checkout.
        return
    allowed = {".orchestra/tasks", ".orchestra/private"}
    if entries.get(".orchestra/kb") == "tree" and _nested_kb_scope(scope, repo):
        allowed.add(".orchestra/kb")
    if any(path not in allowed or kind != "tree" for path, kind in entries.items()):
        raise WorktreeLayoutConflict(
            f"ORCHESTRA_LAYOUT_MISSING: selected branch '{branch}' in {repo} has managed "
            "state without .orchestra/layout.json. Check the branch layout and project scope."
        )


def create_worktree(repo_path: str, name: str, task_id: str = "",
                    base_branch: str = "",
                    worktree_cfg: "WorktreeCfg | None" = None,
                    base_commit: str = "", sparse_task_id: str = "", *,
                    include_dotenv: bool = True) -> Worktree:
    from app.worktree_dirs import workspace_directory

    repo = validate_repo_root(repo_path)
    if base_branch and base_commit:
        raise ValueError("pass either base_branch or base_commit, not both")
    with repo_mutation_lock(repo):
        if base_commit:
            base_ref = _resolve_commit_oid(repo, base_commit)
        else:
            base_ref = "refs/heads/" + resolve_base_branch(str(repo), base_branch)

        # Слаг от repo root, НЕ от scope сессии: родитель может спавнить в чужой проект,
        # и тогда scope-имя папки/ветки врёт про то, какому репозиторию worktree принадлежит.
        repo_slug = _slugify(str(repo))
        wt_dir = WORKTREE_ROOT / repo_slug
        # A restrictive service umask can remove owner execute from directories.
        # Repair only the managed buckets and set the mask in checkout children.
        for directory in (WORKTREE_ROOT, wt_dir):
            with workspace_directory(directory, create=True, repair=True):
                pass
        wt_path = wt_dir / name

        branch = _worker_branch(repo, name, task_id)

        if wt_path.exists():
            raise ValueError(f"worktree already exists: {wt_path}. Remove session first.")

        name_error = _branch_name_error(repo, branch)
        if name_error:
            raise ValueError(f"Invalid branch name '{branch}': {name_error}")

        branch_initial_oid = _inspect_branch_ref(repo, branch)
        branch_created = branch_initial_oid is None
        if branch_created:
            branch_initial_oid = _resolve_commit_oid(repo, base_ref)
        if not include_dotenv:
            tree = _git_cmd(
                ["git", "ls-tree", "-r", "-z", "--name-only", branch_initial_oid],
                cwd=str(repo), capture_output=True, text=True, errors="surrogateescape",
            )
            if tree.returncode != 0:
                raise RuntimeError("could not inspect Hub worktree source for tracked .env files")
            if any(_is_dotenv_path(Path(path)) for path in tree.stdout.split("\0")):
                raise ValueError("Hub worktrees require a source tree without tracked .env files")
        sparse_rule = sparse_worktree.resolve_rule(
            worktree_cfg.sparse if worktree_cfg is not None else None, repo)
        no_checkout = ["--no-checkout"] if sparse_rule else []
        if branch_created:
            result = _git_cmd(
                ["git", "worktree", "add", *no_checkout, "--detach", str(wt_path), branch_initial_oid],
                cwd=str(repo), capture_output=True, text=True, umask=0o077,
            )
        else:
            if _is_branch_checked_out_elsewhere(str(repo), branch, wt_path):
                raise ValueError(f"Branch '{branch}' is checked out in another worktree.")
            result = _git_cmd(
                ["git", "worktree", "add", *no_checkout, str(wt_path), branch],
                cwd=str(repo), capture_output=True, text=True, umask=0o077,
            )
        if result.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {result.stderr.strip()}")
        if sparse_rule:
            try:
                _enter_sparse_or_full(
                    repo, wt_path, sparse_rule,
                    sparse_worktree.task_id_from_branch(branch) or sparse_task_id,
                    branch_initial_oid or branch,
                )
            except Exception:
                removed = _remove_linked_locked(repo, wt_path)
                if removed.returncode:
                    raise RuntimeError(f"sparse worktree cleanup failed: {removed.stderr.strip()}")
                raise

        if branch_created:
            try:
                _create_branch_ref(repo, branch, branch_initial_oid)
            except RuntimeError as create_error:
                removed = _remove_linked_locked(repo, wt_path)
                if removed.returncode != 0:
                    detail = removed.stderr.strip() or removed.stdout.strip()
                    raise RuntimeError(
                        f"{create_error}; detached worktree cleanup failed: {detail}"
                    ) from create_error
                raise
            checkout = _git_cmd(
                ["git", "checkout", branch],
                cwd=str(wt_path), capture_output=True, text=True, umask=0o077,
            )
            if checkout.returncode != 0:
                removed = _remove_linked_locked(repo, wt_path)
                detail = checkout.stderr.strip() or checkout.stdout.strip()
                if removed.returncode != 0:
                    cleanup_detail = removed.stderr.strip() or removed.stdout.strip()
                    detail = f"{detail}; worktree cleanup failed: {cleanup_detail}"
                raise RuntimeError(
                    f"git checkout created branch failed: {detail}; "
                    f"branch '{branch}' was preserved"
                )

        # worktree_cfg задан → правила манифеста (copies + symlinks) и ТОЛЬКО они.
        # None → upstream-fallback: хардкод PROJECT_FILES, симлинков нет.
        copies = worktree_cfg.copies if worktree_cfg is not None else list(PROJECT_FILES)
        try:
            planted: list[str] = []
            tracked = tracked_paths(wt_path, copies)
            for fname in copies:
                if not include_dotenv and _is_dotenv_path(Path(fname)):
                    continue
                src = _resolve_src(repo, fname)
                if src is None:
                    continue
                if not include_dotenv and _is_dotenv_source(repo, src):
                    continue
                if fname in tracked:
                    # Репозиторий версионирует этот файл сам → его версия уже в worktree,
                    # а перезапись сделала бы дерево воркера грязным навсегда.
                    logger.info(f"'{fname}' is tracked by {repo} — copy skipped")
                    continue
                dst = wt_path / fname
                if not _within(dst.parent, wt_path):
                    raise ValueError(f"copy target '{fname}' escapes worktree")
                _copy_file(src, dst)
                planted.append(fname)
            if worktree_cfg is not None:
                for sl in worktree_cfg.symlinks:
                    planted_ok = _apply_symlink(repo, wt_path, sl, include_dotenv=include_dotenv)
                    if planted_ok or include_dotenv:
                        planted.append(sl.target)
            _exclude_worktree_artifacts(wt_path, planted)
            # Reports alone are source-only (V-1069). Planting private + its
            # ignore file would manufacture managed state and break prompt load.
            if private_folder.has_worker_memory_project_state(repo):
                private_folder.ensure_private(wt_path)
            sync_agents_md(str(wt_path), source_repo=repo)
        except Exception as setup_error:
            cleanup_errors: list[str] = []
            branch_deleted = False
            if branch_created:
                current_branch = _git_cmd(
                    ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                    cwd=str(wt_path), capture_output=True, text=True,
                )
                try:
                    current_oid = _inspect_branch_ref(repo, branch)
                except RuntimeError as inspect_error:
                    current_oid = None
                    cleanup_errors.append(str(inspect_error))
                ownership_changed = (
                    current_branch.returncode != 0
                    or current_branch.stdout.strip() != branch
                    or current_oid != branch_initial_oid
                )
                if cleanup_errors or ownership_changed:
                    cleanup_errors.append(
                        f"created branch ownership changed; preserving worktree and {branch}"
                    )
                else:
                    deleted = _git_cmd(
                        [
                            "git", "update-ref", "-d",
                            f"refs/heads/{branch}", branch_initial_oid,
                        ],
                        cwd=str(repo), capture_output=True, text=True,
                    )
                    if deleted.returncode != 0:
                        cleanup_errors.append(
                            "branch delete: "
                            f"{deleted.stderr.strip() or deleted.stdout.strip()}"
                        )
                    else:
                        branch_deleted = True
            if not cleanup_errors:
                removed = _remove_linked_locked(repo, wt_path)
                if removed.returncode != 0:
                    cleanup_errors.append(
                        "worktree remove: "
                        f"{removed.stderr.strip() or removed.stdout.strip()}"
                    )
                if removed.returncode and branch_deleted:
                    restored = _git_cmd(
                        [
                            "git", "update-ref", f"refs/heads/{branch}",
                            branch_initial_oid, "",
                        ],
                        cwd=str(repo), capture_output=True, text=True,
                    )
                    if restored.returncode != 0:
                        cleanup_errors.append(
                            "branch restore after failed removal: "
                            f"{restored.stderr.strip() or restored.stdout.strip()}"
                        )
            if branch_created and not cleanup_errors:
                remaining_ref = _inspect_branch_ref(repo, branch)
                if remaining_ref is not None:
                    cleanup_errors.append(
                        f"created branch {branch} remains at {remaining_ref}"
                    )
            if cleanup_errors:
                raise RuntimeError(
                    f"worktree setup failed: {setup_error}; "
                    f"cleanup failed: {'; '.join(cleanup_errors)}"
                ) from setup_error
            raise

        return Worktree(
            path=str(wt_path), branch=branch, branch_created=branch_created,
            initial_head=branch_initial_oid,
        )


def discard_prepared_worktree(repo_path: str, worktree: Worktree) -> None:
    """Remove an unpublished worktree and only the branch this spawn created."""
    repo = validate_repo_root(repo_path)
    wt_path = Path(worktree.path)
    with repo_mutation_lock(repo):
        if not wt_path.exists():
            if _worktree_registered(repo, wt_path):
                raise RuntimeError(
                    f"prepared worktree directory is missing but '{wt_path}' "
                    "remains registered"
                )
            if worktree.branch_created:
                remaining = _inspect_branch_ref(repo, worktree.branch)
                if remaining is not None:
                    raise RuntimeError(
                        f"prepared worktree disappeared but created branch "
                        f"'{worktree.branch}' remains at {remaining}"
                    )
            return

        _verify_linked(repo, wt_path)
        branch_deleted = False
        if worktree.branch_created:
            if not worktree.initial_head:
                raise RuntimeError(
                    f"cannot prove ownership of created branch '{worktree.branch}'"
                )
            actual_branch = _git_cmd(
                ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                cwd=str(wt_path), capture_output=True, text=True,
            )
            actual_head = _git_cmd(
                ["git", "rev-parse", "HEAD"],
                cwd=str(wt_path), capture_output=True, text=True,
            )
            current_ref = _inspect_branch_ref(repo, worktree.branch)
            if (
                actual_branch.returncode != 0
                or actual_branch.stdout.strip() != worktree.branch
                or actual_head.returncode != 0
                or actual_head.stdout.strip() != worktree.initial_head
                or current_ref != worktree.initial_head
            ):
                raise RuntimeError(
                    f"prepared worktree ownership changed; preserving "
                    f"'{worktree.path}' and branch '{worktree.branch}'"
                )
            deleted = _git_cmd(
                [
                    "git", "update-ref", "-d", f"refs/heads/{worktree.branch}",
                    worktree.initial_head,
                ],
                cwd=str(repo), capture_output=True, text=True,
            )
            if deleted.returncode != 0:
                detail = deleted.stderr.strip() or deleted.stdout.strip()
                raise RuntimeError(
                    f"cannot delete prepared branch '{worktree.branch}': {detail}"
                )
            branch_deleted = True

        removed = _remove_linked_locked(repo, wt_path)
        if removed.returncode != 0:
            removal_detail = removed.stderr.strip() or removed.stdout.strip()
            restore_error = ""
            if branch_deleted:
                restored = _git_cmd(
                    [
                        "git", "update-ref", f"refs/heads/{worktree.branch}",
                        worktree.initial_head, "",
                    ],
                    cwd=str(repo), capture_output=True, text=True,
                )
                if restored.returncode != 0:
                    restore_error = (
                        "; branch restore failed: "
                        f"{restored.stderr.strip() or restored.stdout.strip()}"
                    )
            raise RuntimeError(
                f"cannot discard prepared worktree '{wt_path}': "
                f"{removal_detail or 'worktree remains registered'}{restore_error}"
            )

        if branch_deleted:
            remaining = _inspect_branch_ref(repo, worktree.branch)
            if remaining is not None:
                raise RuntimeError(
                    f"discarded worktree but created branch '{worktree.branch}' "
                    f"remains at {remaining}"
                )


def _resolve_repo(worktree_path: str, fallback_repo: str, *, discover: bool = False) -> Path:
    wt = Path(worktree_path).resolve() if discover else Path(worktree_path).absolute()
    git_common = _git_cmd(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(wt), capture_output=True, text=True, **({"env": _git_env()} if discover else {}),
    )
    if git_common.returncode == 0:
        git_dir = Path(git_common.stdout.strip())
        if not git_dir.is_absolute():
            git_dir = (wt / git_dir).resolve()
        return git_dir.parent
    return Path(fallback_repo).resolve() if discover else Path(fallback_repo).absolute()


def _clean_worktree_error(
    path: Path, label: str, changed_paths: list[str] | None = None,
    *, hub_inputs: dict[str, str] | None = None,
) -> str | None:
    status = _worktree_status(str(path), nul=True)
    if status.returncode != 0:
        detail = status.stderr.strip() or status.stdout.strip()
        return f"cannot inspect {label} working tree: {detail}"
    records = iter(status.stdout.split("\0"))
    dirty_files = []
    for record in records:
        if not record:
            continue
        if record[:2] == "??" and hub_inputs and record[3:] in hub_inputs:
            continue
        paths = [record[3:]]
        if "R" in record[:2] or "C" in record[:2]:
            paths.append(next(records, ""))
        for dirty in paths:
            if changed_paths is None or any(
                dirty == changed or dirty.startswith(changed + "/")
                or changed.startswith(dirty + "/") for changed in changed_paths
            ):
                dirty_files.append(dirty)
    dirty_lines = dirty_files
    if not dirty_lines:
        return None
    suffix = f", +{len(dirty_lines) - 10} more" if len(dirty_lines) > 10 else ""
    return (
        f"{label} working tree is dirty at '{path.resolve()}' "
        f"({len(dirty_lines)} file(s): "
        f"{', '.join(dirty_files[:10])}{suffix}) — commit or discard first"
        + _sparse_hidden_hint(path, dirty_files)
    )


_EMPTY_TREE_OID = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _diff_tree_paths(cwd: str, base_ref: str, tree_oid: str) -> list[str]:
    diff = _git_cmd(
        ["git", "diff-tree", "-r", "--name-only", "--no-renames", "-z", base_ref, tree_oid],
        cwd=cwd, capture_output=True, text=True,
    )
    if diff.returncode != 0:
        detail = diff.stderr.strip() or diff.stdout.strip() or f"exit {diff.returncode}"
        raise RuntimeError(f"cannot inspect landed paths: {detail}")
    return [path for path in diff.stdout.split("\0") if path]


def _paths_collide(a: str, b: str) -> bool:
    left = a.rstrip("/")
    right = b.rstrip("/")
    return bool(left and right) and (
        left == right or left.startswith(right + "/") or right.startswith(left + "/")
    )


def _target_dirty_overlap(
    target_wt: str | Path,
    target_ref: str,
    worker_head: str,
    *,
    expected_tree: str = "",
) -> dict:
    """Classify dirty paths in ``target_wt`` into overlapping vs unrelated against landed paths."""
    wt_str = str(Path(target_wt).absolute())
    status = _worktree_status(wt_str, nul=True)
    if status.returncode != 0:
        detail = status.stderr.strip() or status.stdout.strip() or f"exit {status.returncode}"
        raise RuntimeError(f"cannot inspect target working tree: {detail}")

    dirty_entries: list[list[str]] = []
    records = iter(status.stdout.split("\0"))
    for record in records:
        if not record:
            continue
        paths = [record[3:]]
        if "R" in record[:2] or "C" in record[:2]:
            orig = next(records, "")
            if orig:
                paths.append(orig)
        dirty_entries.append(paths)

    if not dirty_entries:
        return {"overlapping": [], "unrelated_count": 0}

    if expected_tree:
        landed_paths = _diff_tree_paths(wt_str, target_ref, expected_tree)
    elif target_ref == worker_head:
        landed_paths = []
    else:
        precheck = _git_cmd(
            [
                "git", "merge-tree", "--write-tree",
                "--name-only", "--no-messages", "-z",
                target_ref, worker_head,
            ],
            cwd=wt_str, capture_output=True, text=True,
        )
        if precheck.returncode == 0:
            computed_tree = precheck.stdout.split("\0")[0].strip()
            landed_paths = _diff_tree_paths(wt_str, target_ref, computed_tree)
        else:
            mt_records = precheck.stdout.split("\0")
            tree_oid = mt_records[0].strip() if mt_records else ""
            conflict_files = [path for path in mt_records[1:] if path]
            if precheck.returncode == 1 and conflict_files:
                landed_set: list[str] = []
                if tree_oid:
                    landed_set.extend(_diff_tree_paths(wt_str, target_ref, tree_oid))
                for cf in conflict_files:
                    if cf not in landed_set:
                        landed_set.append(cf)
                landed_paths = landed_set
            else:
                mb = _git_cmd(
                    ["git", "merge-base", target_ref, worker_head],
                    cwd=wt_str, capture_output=True, text=True,
                )
                if mb.returncode != 0:
                    # Unrelated histories fallback (read-only): every path in worker_head.
                    diff = _git_cmd(
                        ["git", "diff", "--name-only", "--no-renames", "-z", _EMPTY_TREE_OID, worker_head],
                        cwd=wt_str, capture_output=True, text=True,
                    )
                    if diff.returncode != 0:
                        detail = diff.stderr.strip() or diff.stdout.strip() or f"exit {diff.returncode}"
                        raise RuntimeError(f"cannot inspect worker paths: {detail}")
                    landed_paths = [path for path in diff.stdout.split("\0") if path]
                else:
                    detail = precheck.stderr.strip() or precheck.stdout.strip() or f"exit {precheck.returncode}"
                    raise RuntimeError(f"cannot compute merge preview: {detail}")

    overlapping: list[str] = []
    unrelated_count = 0
    for entry in dirty_entries:
        hits = [p for p in entry if any(_paths_collide(p, landed) for landed in landed_paths)]
        if hits:
            for hit in hits:
                if hit not in overlapping:
                    overlapping.append(hit)
        else:
            unrelated_count += 1
    return {"overlapping": overlapping, "unrelated_count": unrelated_count}


def _find_pre_commit_hook(target_wt: Path) -> Path | None:
    """Locate executable pre-commit hook honoring core.hooksPath and linked worktrees."""
    res = _git_cmd(
        ["git", "rev-parse", "--git-path", "hooks/pre-commit"],
        cwd=str(target_wt), capture_output=True, text=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    hook = Path(res.stdout.strip())
    if not hook.is_absolute():
        hook = (target_wt / hook).resolve()
    return hook if (hook.is_file() and os.access(hook, os.X_OK)) else None


def _run_pre_commit_hook(target_wt: Path, expected_tree: str) -> str | None:
    """Run executable pre-commit hook against an isolated temp index holding ``expected_tree``.

    Returns None when no executable hook exists or hook exits 0; otherwise returns the
    formatted error string without mutating ``target_wt`` or its real index.
    """
    hook = _find_pre_commit_hook(target_wt)
    if hook is None:
        return None
    git_dir = _git_cmd(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=str(target_wt), capture_output=True, text=True,
    )
    if git_dir.returncode != 0 or not git_dir.stdout.strip():
        detail = git_dir.stderr.strip() or git_dir.stdout.strip() or f"exit {git_dir.returncode}"
        return f"squash commit failed: cannot locate git dir for pre-commit hook: {detail}"
    fd, tmp_index = tempfile.mkstemp(prefix="orchestra-hook-index-", dir=git_dir.stdout.strip())
    os.close(fd)
    os.unlink(tmp_index)  # read-tree expects either a valid index or an absent file.
    try:
        env = {**bounded_git_env(target_wt), "GIT_INDEX_FILE": tmp_index}
        read = _git_cmd(
            ["git", "read-tree", expected_tree],
            cwd=str(target_wt), env=env, capture_output=True, text=True,
        )
        if read.returncode != 0:
            detail = read.stderr.strip() or read.stdout.strip() or f"exit {read.returncode}"
            return f"squash commit failed: cannot prepare isolated hook index: {detail}"
        try:
            ran = _git_cmd(
                [str(hook)],
                cwd=str(target_wt), env=env, capture_output=True, text=True,
            )
        except OSError as exc:
            return f"squash commit failed: pre-commit hook execution failed: {exc}"
        if ran.returncode != 0:
            detail = "\n".join(
                part for part in (ran.stdout.strip(), ran.stderr.strip()) if part
            ) or f"pre-commit hook exit code {ran.returncode}"
            return f"squash commit failed: {detail}"
        return None
    finally:
        Path(tmp_index).unlink(missing_ok=True)


def _sparse_hidden_hint(path: Path, dirty: list[str]) -> str:
    """Explain dirty paths that git cannot stage because they lie outside a sparse checkout:
    `git add -A` returns 0 for a modified tracked file there and the commit silently lacks it, so
    the plain 'commit or discard' advice would send the worker round in a circle."""
    if not sparse_worktree.is_orchestra_sparse(path, _git_cmd):
        return ""
    hidden = sparse_worktree.hidden_paths(path, [d.strip('"') for d in dirty], _git_cmd)
    if not hidden:
        return ""
    prefixes = sparse_worktree.current_exclude(path, _git_cmd)
    dirs = sorted({sparse_worktree.suggest_dir(p, prefixes) for p in hidden})
    return (
        f". {len(hidden)} of them lie outside this worktree's sparse checkout, so git add and "
        f"commit skip them (first: {', '.join(hidden[:3])}). Run "
        + "; ".join(f"`git sparse-checkout add {d}`" for d in dirs[:5])
        + ", then git add and commit the files again"
    )


def _branch_name_error(repo: Path, name: str) -> str:
    """'' — git примет name как имя локальной ветки; иначе текст его отказа."""
    verdict = _git_cmd(["git", "check-ref-format", "--branch", name],
                       cwd=str(repo), capture_output=True, text=True)
    if verdict.returncode == 0:
        return ""
    return verdict.stderr.strip() or f"exit {verdict.returncode}"


def _get_commit_messages(repo: str, branch: str, base: str) -> list[str]:
    """Return subject lines of commits in branch not in base."""
    rev_range = f"{base}..{branch}" if base else branch
    log = _git_cmd(
        ["git", "log", rev_range, "--format=%s", "--reverse"],
        cwd=repo, capture_output=True, text=True,
    )
    if log.returncode != 0 or not log.stdout.strip():
        return []
    return [line for line in log.stdout.strip().splitlines() if line.strip()]


_RESERVED_OPERATION_TRAILER_RE = re.compile(
    r"^[ \t]*Orchestra-Operation[ \t]*:", re.IGNORECASE | re.MULTILINE,
)
_RESERVED_OPERATION_TRAILER_VALUE_RE = re.compile(
    r"^[ \t]*Orchestra-Operation[ \t]*:[ \t]*(.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


_HEADER_TASK_REFS_RE = re.compile(
    r"^\s*((?:#[0-9]+|#?[A-Z]{1,5}-[0-9]+)(?:\s*,\s*(?:#[0-9]+|#?[A-Z]{1,5}-[0-9]+))*)\s*:"
)
_ONE_TASK_REF_RE = re.compile(r"#([0-9]+)|([A-Z]{1,5})-([0-9]+)")


def _leading_task_refs(message: str) -> list[str]:
    """Task refs from the canonical leading ``#N[, #N]*:`` header only.

    Prose matches the historical ref pattern: ``UTF-8``, ``GPT-5`` and ``SHA-256``
    all look like ``PREFIX-N``. Resolving them as tasks refuses honest merges and
    links the squash to the numeric tail (``UTF-8`` -> ``#8``), so a ref counts
    only in the header position. The prefix stays case-sensitive on purpose:
    ``wip-2:`` is a word.
    """
    header = _HEADER_TASK_REFS_RE.match(message)
    if not header:
        return []
    refs: list[str] = []
    for match in _ONE_TASK_REF_RE.finditer(header.group(1)):
        ref = match.group(1) or f"{match.group(2)}-{match.group(3)}"
        if ref not in refs:
            refs.append(ref)
    return refs


def _extract_task_refs(messages: list[str]) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()
    for message in messages:
        for ref in _leading_task_refs(message):
            if ref not in seen:
                seen.add(ref)
                refs.append(ref)
    return refs


def _inspect_candidate_commits(repo: str, base_ref: str, worker_head: str) -> dict:
    log = _git_cmd(
        [
            "git", "log", "-z", "--reverse", f"{base_ref}..{worker_head}",
            "--format=%H%x00%s%x00%B",
        ],
        cwd=repo, capture_output=True, text=True,
    )
    if log.returncode != 0:
        detail = log.stderr.strip() or log.stdout.strip() or f"exit {log.returncode}"
        raise RuntimeError(f"cannot inspect candidate commits: {detail}")
    fields = log.stdout.split("\0")
    if fields and not fields[-1]:
        fields.pop()
    if len(fields) % 3:
        raise RuntimeError("cannot inspect candidate commits: malformed git log output")
    subjects: list[str] = []
    for offset in range(0, len(fields), 3):
        commit, subject, body = fields[offset:offset + 3]
        if _RESERVED_OPERATION_TRAILER_RE.search(body):
            trailers = _RESERVED_OPERATION_TRAILER_VALUE_RE.findall(body)
            from app.merge_operations import operation_created_target_commit

            # Long-lived branches can inherit an earlier Orchestra target commit whose
            # content reached current main under a different squash SHA. Exact durable
            # operation→commit identity separates that history from an authored spoof.
            if not (
                len(trailers) == 1
                and operation_created_target_commit(trailers[0], commit)
            ):
                raise ValueError(
                    "worker commit contains reserved Orchestra-Operation: trailer"
                )
        subjects.append(subject)
    return {"refs": _extract_task_refs(subjects), "messages": subjects}


def _strip_leading_task_refs(summary: str) -> str:
    """Drop the header this module recognises as refs — and nothing else.

    A second, looser notion of "ref" here used to eat honest text (``wip-2:``),
    so the header is stripped only when `_leading_task_refs` actually claims it.
    """
    if not _leading_task_refs(summary):
        return summary
    return _HEADER_TASK_REFS_RE.sub("", summary, count=1).lstrip()


def _build_squash_message(
    branch: str, messages: list[str], acceptance_note: str = "", *, proof: dict | None = None,
) -> str:
    """Build squash commit message with task refs prefix and message list.

    Squash merge collapses N worker commits into one clean main-branch commit.
    The message aggregates all task refs so PM tooling can link the merge to tasks.
    """
    # `#248` and `PAR-248` are the same task: dedup AFTER the numeric collapse,
    # or one branch carrying both spellings emits `#248, #248:` into main forever.
    all_refs: list[str] = []
    for ref in _extract_task_refs(messages):
        numeric = ref if ref.startswith("V-") else f"#{ref.rsplit('-', 1)[-1]}"
        if numeric not in all_refs:
            all_refs.append(numeric)

    note = acceptance_note.strip()
    if note:
        note = note.splitlines()[0]
    # A pinned test can be green on both trees. Only the submitted independent
    # result warrants red_green. Keep other acceptance claims out of the title.
    stamp = ""
    if proof:
        label = proof["check_status"]
        if proof["independent"]:
            label = f"{proof['provenance']} {proof['reason']}"
        stamp = f"[proof: {label}] "
    note_in_body = bool(proof and not proof["independent"])
    if note and not note_in_body:
        summary = note
    elif messages:
        summary = messages[-1]
    else:
        summary = f"merge {branch}"
    summary = _strip_leading_task_refs(summary)

    prefix = ", ".join(all_refs) + ": " if all_refs else ""
    header = f"{prefix}{stamp}{summary}"
    if note and note_in_body:
        header += f"\n\nAcceptance note: {note}"

    body_lines = "\n".join(f"- {m}" for m in messages)
    if len(messages) > 1:
        return f"{header}\n\nSquashed commits:\n{body_lines}"
    return header


def _validated_squash_message(
    branch: str,
    messages: list[str],
    candidate_refs: list[str],
    primary_task_ref: str,
    operation_id: str = "",
    acceptance_note: str = "",
    proof: dict | None = None,
) -> str:
    message = _build_squash_message(
        branch, messages, acceptance_note, **({"proof": proof} if proof else {}),
    )
    expected_refs = candidate_refs or ([primary_task_ref] if primary_task_ref else [])
    if not candidate_refs and primary_task_ref:
        message = f"{primary_task_ref if primary_task_ref.startswith('V-') else '#' + primary_task_ref}: {message}"
    subject = message.splitlines()[0] if message else ""
    emitted_refs = [ref if ref.startswith("V-") else ref.rsplit("-", 1)[-1] for ref in _extract_task_refs([subject])]
    if emitted_refs != expected_refs:
        raise ValueError(
            "squash subject task refs changed under repository lock: "
            f"expected {expected_refs}, found {emitted_refs}"
        )
    if operation_id:
        # Отдельным paragraph'ом и последним: так его читает `git interpret-trailers`,
        # и по нему операция узнаёт СВОЙ коммит, когда журнал потерян.
        message = f"{message}\n\nOrchestra-Operation: {operation_id}"
    return message


def _cherry_pick_branch(
    repo: str,
    target_before: str,
    source_ref: str,
) -> tuple[str, int, dict | None]:
    """Cherry-pick all commits from ``source_ref`` onto ``target_before`` in a temp detached worktree.

    Fallback for unrelated histories: computes ``expected_tree`` without touching any live
    worktree, cleans up the temporary worktree in ``finally``, and lets the caller land via
    the common plumbing path.
    """
    rev_list = _git_cmd(
        ["git", "rev-list", "--reverse", source_ref],
        cwd=repo, capture_output=True, text=True,
    )
    if rev_list.returncode != 0 or not rev_list.stdout.strip():
        return "", 0, {
            "ok": False,
            "error": f"cannot list commits on {source_ref}: {rev_list.stderr.strip()}",
        }

    commits = rev_list.stdout.strip().splitlines()
    logger.info("cherry-pick fallback: %d commits from %s", len(commits), source_ref)

    tmp_dir = tempfile.mkdtemp(prefix="orchestra-cherrypick-")
    tmp_wt = Path(tmp_dir) / "wt"
    worktree_added = False
    try:
        added = _git_cmd(
            ["git", "worktree", "add", "--detach", str(tmp_wt), target_before],
            cwd=repo, capture_output=True, text=True,
        )
        if added.returncode != 0:
            detail = added.stderr.strip() or added.stdout.strip() or f"exit {added.returncode}"
            return "", 0, {
                "ok": False,
                "error": f"cannot create temporary cherry-pick worktree: {detail}",
            }
        worktree_added = True

        for i, sha in enumerate(commits):
            cp = _git_cmd(
                ["git", "cherry-pick", "--no-commit", "--allow-empty", sha],
                cwd=str(tmp_wt), capture_output=True, text=True,
            )
            if cp.returncode != 0:
                cp_err = cp.stderr.strip() or cp.stdout.strip()
                if "nothing to commit" in cp_err or "empty" in cp_err.lower():
                    cp_head = _git_cmd(
                        ["git", "rev-parse", "--git-path", "CHERRY_PICK_HEAD"],
                        cwd=str(tmp_wt), capture_output=True, text=True,
                    )
                    if cp_head.returncode == 0 and cp_head.stdout.strip():
                        p = Path(cp_head.stdout.strip())
                        if not p.is_absolute():
                            p = tmp_wt / p
                        p.unlink(missing_ok=True)
                    continue
                return "", 0, {
                    "ok": False,
                    "error": (
                        f"cherry-pick failed on commit {sha[:7]} "
                        f"({i + 1}/{len(commits)}): {cp_err}"
                    ),
                }

        written = _git_cmd(
            ["git", "write-tree"],
            cwd=str(tmp_wt), capture_output=True, text=True,
        )
        if written.returncode != 0 or not written.stdout.strip():
            detail = written.stderr.strip() or written.stdout.strip() or f"exit {written.returncode}"
            return "", 0, {
                "ok": False,
                "error": f"cherry-pick write-tree failed: {detail}",
            }
        return written.stdout.strip(), len(commits), None
    finally:
        if worktree_added:
            removed = _remove_linked_locked(Path(repo), tmp_wt)
            if removed.returncode:
                logger.warning("temporary worktree cleanup failed: %s", removed.stderr.strip())
        try:
            Path(tmp_dir).rmdir()
        except OSError as error:
            logger.warning("temporary worktree directory retained: %s", error)


def _reset_worktree_to_ref(worktree_path: str, ref: str, repo_path: str) -> None:
    wt = Path(worktree_path).absolute()
    repo = _resolve_repo(worktree_path, repo_path)
    rev = _git_cmd(
        ["git", "rev-parse", ref],
        cwd=str(repo), capture_output=True, text=True,
    )
    if rev.returncode != 0:
        logger.warning(f"_reset_worktree_to_ref: cannot resolve {ref}: {rev.stderr.strip()}")
        return
    target_sha = rev.stdout.strip()
    reset = _git_cmd(
        ["git", "reset", "--hard", target_sha],
        cwd=str(wt), capture_output=True, text=True,
    )
    if reset.returncode != 0:
        logger.warning(f"_reset_worktree_to_ref: reset failed in {wt}: {reset.stderr.strip()}")
    else:
        logger.info(f"_reset_worktree_to_ref: {wt} reset to {ref} ({target_sha[:8]})")


def classify_head_drift(
    worktree_path: str, expected_branch: str, expected_head: str,
) -> dict:
    """Классифицировать расхождение запомненной личности воркера с живым git.

    Между тем, как merge_worker снял снимок, и тем, как он дошёл до git, стоит ожидание
    чужого хода (десятки секунд). Воркер за это время ОБЯЗАН закоммитить — этого требует
    его собственный промпт. Такое продвижение той же ветки безобидно: отказ от него ничего
    не защищает, потому что повторный merge_worker секундой позже сольёт тот же коммит.

    Возвращает class: SAME | BENIGN_ADVANCE | FATAL. FATAL всегда с причиной, названной
    словами, — «HEAD changed» не отличает коммит воркера от переписанной истории.
    """
    try:
        actual_branch, actual_head = inspect_worktree_identity(worktree_path)
    except RuntimeError as e:
        return {
            "class": "FATAL", "actual_branch": "", "actual_head": "",
            "reason": f"cannot inspect worker identity: {e}",
        }
    out = {"class": "SAME", "actual_branch": actual_branch, "actual_head": actual_head,
           "reason": ""}
    if expected_branch and actual_branch != expected_branch:
        out["class"] = "FATAL"
        out["reason"] = f"branch changed: {expected_branch} → {actual_branch}"
        return out
    if not expected_head or actual_head == expected_head:
        return out
    known = _git_cmd(
        ["git", "rev-parse", "--quiet", "--verify", f"{expected_head}^{{commit}}"],
        cwd=str(Path(worktree_path).absolute()), capture_output=True, text=True,
    )
    if known.returncode != 0:
        out["class"] = "FATAL"
        out["reason"] = f"pinned commit {expected_head} unknown to repository"
        return out
    ancestor = _git_cmd(
        ["git", "merge-base", "--is-ancestor", expected_head, actual_head],
        cwd=str(Path(worktree_path).absolute()), capture_output=True, text=True,
    )
    if ancestor.returncode == 0:
        out["class"] = "BENIGN_ADVANCE"
        out["reason"] = (
            f"worker advanced {expected_branch or actual_branch} from {expected_head} "
            f"to {actual_head} after the operation was accepted"
        )
        return out
    out["class"] = "FATAL"
    out["reason"] = (
        f"history rewritten: {expected_head} is not an ancestor of {actual_head} "
        f"(rebase/amend/reset)"
    )
    return out


def inspect_worktree_identity(worktree_path: str) -> tuple[str, str]:
    """Return the current local branch and HEAD for later in-lock comparison."""
    bounded_git_env(worktree_path)
    wt = Path(worktree_path).absolute()
    try:
        branch = _git_cmd(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=str(wt), capture_output=True, text=True,
        )
    except OSError as e:
        raise RuntimeError(f"cannot inspect worker branch: {type(e).__name__}: {e}") from e
    if branch.returncode != 0:
        detail = branch.stderr.strip() or branch.stdout.strip() or f"exit {branch.returncode}"
        raise RuntimeError(f"cannot inspect worker branch: {detail}")
    try:
        head = _git_cmd(
            ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True,
        )
    except OSError as e:
        raise RuntimeError(f"cannot inspect worker HEAD: {type(e).__name__}: {e}") from e
    if head.returncode != 0:
        detail = head.stderr.strip() or head.stdout.strip() or f"exit {head.returncode}"
        raise RuntimeError(f"cannot inspect worker HEAD: {detail}")
    return branch.stdout.strip(), head.stdout.strip()


def _compute_merge_tree(
    repo: Path,
    target_before: str,
    worker_head: str,
    branch: str,
) -> tuple[str, int, list[str], bool, dict | None]:
    """Compute ``expected_tree`` without mutating any live worktree."""
    repo_str = str(repo)
    merge_base = _git_cmd(
        ["git", "merge-base", target_before, worker_head],
        cwd=repo_str, capture_output=True, text=True,
    )
    unrelated = merge_base.returncode != 0
    if unrelated:
        logger.info("unrelated histories for %s — using cherry-pick", branch)
        expected_tree, commits_merged, err = _cherry_pick_branch(
            repo_str, target_before, worker_head,
        )
        if err is not None:
            return "", 0, [], True, err
        messages = _get_commit_messages(repo_str, worker_head, "")
        return expected_tree, commits_merged, messages, True, None

    precheck = _git_cmd(
        [
            "git", "merge-tree", "--write-tree",
            "--name-only", "--no-messages", "-z",
            target_before, worker_head,
        ],
        cwd=repo_str, capture_output=True, text=True,
    )
    if precheck.returncode != 0:
        records = precheck.stdout.split("\0")
        conflict_files = [path for path in records[1:] if path]
        tree_oid = records[0].strip() if records else ""
        if ".gitignore" in conflict_files and tree_oid:
            base_oid = merge_base.stdout.strip()
            merged_gitignore = _gitignore_append_union(
                repo_str, base_oid, target_before, worker_head,
            )
            remaining = [path for path in conflict_files if path != ".gitignore"]
            if merged_gitignore is not None and not remaining:
                expected_tree = _tree_with_gitignore(
                    repo_str, tree_oid, merged_gitignore,
                ) or ""
                if expected_tree:
                    logger.info(
                        "merge precheck resolved append-only .gitignore conflict: repo=%s branch=%s",
                        repo, branch,
                    )
                else:
                    return "", 0, [], False, {
                        "ok": False,
                        "error": "could not prepare merged .gitignore tree",
                    }
            elif merged_gitignore is not None and remaining:
                return "", 0, [], False, _merge_conflict_result(branch, remaining)
            else:
                return "", 0, [], False, _merge_conflict_result(branch, conflict_files)
        elif not conflict_files:
            err = (
                precheck.stderr.strip()
                or precheck.stdout.strip()
                or f"merge-tree exit code {precheck.returncode}"
            )
            logger.error("merge-tree failed: repo=%s branch=%s err=%s", repo, branch, err)
            return "", 0, [], False, {"ok": False, "error": f"merge precheck failed: {err}"}
        else:
            return "", 0, [], False, _merge_conflict_result(branch, conflict_files)
    else:
        # `--write-tree` печатает OID итогового дерева первой записью:
        # это ровно то дерево, которое получит squash-коммит.
        expected_tree = precheck.stdout.split("\0")[0].strip()

    commits_result = _git_cmd(
        ["git", "rev-list", "--count", f"{target_before}..{worker_head}"],
        cwd=repo_str, capture_output=True, text=True,
    )
    commits_merged = int(commits_result.stdout.strip() or "0")
    messages = _get_commit_messages(repo_str, worker_head, target_before)
    return expected_tree, commits_merged, messages, False, None


def merge_worktree_to_main(
    worktree_path: str,
    repo_path: str,
    target_branch: str = "",
    *,
    expected_worker_branch: str = "",
    expected_worker_head: str = "",
    expected_target_head: str = "",
    waive_diff_budget: bool = False,
    waived_by: str = "",
    expected_candidate_refs: list[str] | None = None,
    validated_task_refs: list[str] | None = None,
    primary_task_ref: str = "",
    operation_id: str = "",
    prepare: Callable[[str, str], None] | None = None,
    resolve_refs: Callable[[list[str]], list[str]] | None = None,
    commit_receipt: Callable[[dict], dict] | None = None,
    acceptance_note: str = "",
    proof: dict | None = None,
) -> MergeOutcome:
    wt = Path(worktree_path).absolute()
    repo = _resolve_repo(str(wt), repo_path)
    proof_kwargs = {"proof": proof} if proof else {}

    result = None
    worker_head = ""
    target_before = ""
    diff_insertions = None
    diff_excluded_insertions = None
    target_after = ""
    worker_branch = ""
    mutation_started = False
    target_commit_succeeded = False
    merge_cwd = ""
    owner: Path | None = None
    pre_merge_status: str | None = None
    target_unrelated_dirty_count: int | None = None
    target_recheck = None
    prepared_squash_message = ""
    reset_worker_pending = False

    with repo_mutation_lock(repo):
        try:
            target_branch = resolve_base_branch(str(repo), target_branch)
        except Exception as e:
            # Ловим по МЕСТУ, а не по типу: это первый шаг под локом, ни один реф ещё не
            # тронут, поэтому исход Git известен для ЛЮБОГО отказа здесь — ничего не
            # произошло. resolve_base_branch поднимает не только ValueError, но и
            # RuntimeError (битый репозиторий, права) и OSError (нет git); улетев из
            # функции, они попадали в catch-all роута и становились partial/unknown с
            # удержанной резервацией задачи — хотя двумя шагами ниже то же условие
            # возвращается как failed/not_reached.
            from app.errtext import err_text

            return {
                "ok": False,
                "state": "failed",
                "commit_point": "not_reached",
                "error": f"cannot resolve target branch: {err_text(e)}",
                "target_branch": target_branch,
                "target_before": "",
                "target_after": "",
                # Запиннённые роутом значения: отказ обязан описывать воркера не беднее,
                # чем описывал улетавший наружу путь.
                "worker_branch": expected_worker_branch,
                "worker_head": expected_worker_head,
                "conflicts": [],
                "commits_merged": 0,
                # Негодная цель — ошибка запроса, отказ git'а — ошибка окружения.
                "_http_status": 400 if isinstance(e, ValueError) else 500,
            }
        try:
            worker_head_result = _git_cmd(
                ["git", "rev-parse", "HEAD"],
                cwd=str(wt), capture_output=True, text=True,
            )
            if worker_head_result.returncode == 0:
                worker_head = worker_head_result.stdout.strip()
                if expected_worker_head and worker_head != expected_worker_head:
                    result = {
                        "ok": False,
                        "error": (
                            "worker HEAD changed before merge: "
                            f"expected {expected_worker_head}, found {worker_head}"
                        ),
                    }
            else:
                detail = (
                    worker_head_result.stderr.strip()
                    or worker_head_result.stdout.strip()
                    or f"exit {worker_head_result.returncode}"
                )
                result = {"ok": False, "error": f"cannot resolve worker HEAD: {detail}"}
            branch_result = _git_cmd(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(wt), capture_output=True, text=True,
            )
            if branch_result.returncode == 0:
                worker_branch = branch = branch_result.stdout.strip()
                if (
                    result is None
                    and expected_worker_branch
                    and branch != expected_worker_branch
                ):
                    result = {
                        "ok": False,
                        "error": (
                            "worker branch changed before merge: "
                            f"expected {expected_worker_branch}, found {branch}"
                        ),
                    }
            elif result is None:
                result = {
                    "ok": False,
                    "error": f"cannot get branch: {branch_result.stderr.strip()}",
                }
            inputs = {}
            if result is None:
                from app import hub_workspace

                try:
                    inputs = hub_workspace.merge_inputs(wt, worker_head, target_branch)
                except (hub_workspace.HubWorkspaceError, OSError, ValueError) as exc:
                    result = {"ok": False, "error": f"cannot preserve hub inputs: {exc}"}
            if result is None:
                try:
                    from app.diff_budget import (
                        MAX_DIFF_INSERTIONS,
                        budget_error,
                        measure_insertion_counts,
                    )
                    diff_insertions, diff_excluded_insertions = measure_insertion_counts(
                        str(wt), target_branch, **({"input_paths": set(inputs)} if inputs else {}))
                    budget = (
                        ""
                        if waive_diff_budget
                        else budget_error(diff_insertions, MAX_DIFF_INSERTIONS)
                    )
                except RuntimeError as e:
                    result = {"ok": False, "error": str(e)}
                else:
                    if budget:
                        result = {"ok": False, "error": budget}
            if result is None:
                try:
                    # Squash publishes only the final base->head tree and its own message.
                    include_public = forbidden_strings.is_public_repository(repo)
                    guard = forbidden_strings.scan_tree(
                        repo, target_branch, worker_head,
                        forbidden_strings.load_rules(
                            forbidden_strings.list_path(repo), include_public=include_public,
                        )
                        + forbidden_strings.publication_secrets.literal_rules(wt),
                        _build_squash_message(
                            worker_branch or "worker",
                            _get_commit_messages(str(repo), worker_head, target_branch),
                            acceptance_note,
                            **proof_kwargs,
                        ),
                        include_public=include_public,
                    )
                except (RuntimeError, OSError, UnicodeError):
                    result = {"ok": False, "error": "publish guard could not read credential inventory or git objects"}
                else:
                    if guard:
                        result = {
                            "ok": False,
                            "code": "FORBIDDEN_STRING",
                            "error": forbidden_strings.block_message(guard),
                        }
            if result is None:
                from app import hub_workspace

                try:
                    inputs = hub_workspace.merge_inputs(wt, worker_head, target_branch)
                    child_error = _clean_worktree_error(wt, "worker", hub_inputs=inputs)
                except (hub_workspace.HubWorkspaceError, OSError, ValueError) as exc:
                    child_error = f"cannot preserve hub inputs: {exc}"
                if child_error:
                    result = {"ok": False, "error": child_error}
                if result is None:
                    try:
                        target_before_ref = _inspect_branch_ref(repo, target_branch)
                    except RuntimeError as e:
                        # Git refused to read refs at all (ownership, broken repo).
                        # That is not evidence the target branch is missing.
                        result = {"ok": False, "error": str(e)}
                    if result is None:
                        if target_before_ref is None:
                            result = {"ok": False, "error": f"target branch '{target_branch}' does not exist"}
                        else:
                            target_before = target_before_ref
                            if result is None and target_before == worker_head:
                                result = {
                                    "ok": False,
                                    "state": "failed",
                                    "commit_point": "not_reached",
                                    "code": "NO_COMMITS_MERGED",
                                    "error": (
                                        f"target branch '{target_branch}' and worker branch "
                                        f"'{worker_branch}' point to the same commit; refusing "
                                        "to merge the worker branch into its target"
                                    ),
                                    "commits_merged": 0,
                                }
                            if expected_target_head:
                                target_recheck = {
                                    "expected": expected_target_head,
                                    "actual": target_before_ref,
                                    "matched": target_before_ref == expected_target_head,
                                }
                                if not target_recheck["matched"]:
                                    return {
                                        "ok": False,
                                        "state": "failed",
                                        "commit_point": "not_reached",
                                        "code": "TARGET_HEAD_CHANGED",
                                        "error": "target branch moved after admission",
                                        "target_recheck": target_recheck,
                                        "target_branch": target_branch,
                                        "target_before": target_before_ref,
                                        "target_after": target_before_ref,
                                        "worker_branch": worker_branch,
                                        "worker_head": worker_head,
                                        "conflicts": [],
                                        "commits_merged": 0,
                                        "diff_insertions": diff_insertions,
                                        "diff_excluded_insertions": diff_excluded_insertions,
                                    }
                        if result is None and (
                            expected_candidate_refs is not None or resolve_refs is not None
                        ):
                            try:
                                candidate = _inspect_candidate_commits(
                                    str(repo), target_before, worker_head,
                                )
                                actual_refs = candidate["refs"]
                                if (
                                    expected_candidate_refs is not None
                                    and actual_refs != expected_candidate_refs
                                ):
                                    raise ValueError(
                                        "candidate task refs changed under repository lock: "
                                        f"expected {expected_candidate_refs}, found {actual_refs}"
                                    )
                                # Рефы разрешаются в задачи ЗДЕСЬ, под тем же локом и на том
                                # же запиннённом HEAD, что и проверка: между «прочитали» и
                                # «разрешили» воркер уже ничего не может дописать.
                                task_refs = (
                                    resolve_refs(actual_refs) if resolve_refs is not None
                                    else list(validated_task_refs or [])
                                )
                                prepared_squash_message = _validated_squash_message(
                                    branch,
                                    candidate["messages"],
                                    task_refs,
                                    primary_task_ref,
                                    operation_id,
                                    acceptance_note,
                                    proof,
                                )
                            except (RuntimeError, ValueError) as e:
                                result = {"ok": False, "error": str(e)}
                        if result is None:
                            try:
                                owner = _branch_worktree_path(str(repo), target_branch)
                            except RuntimeError as e:
                                result = {"ok": False, "error": str(e)}
                        if result is None:
                            if owner == wt or worker_branch == target_branch:
                                result = {
                                    "ok": False,
                                    "error": "worker branch cannot be merged into itself",
                                }
                            else:
                                expected_tree, commits_merged, messages, unrelated, err = _compute_merge_tree(
                                    repo, target_before, worker_head, branch,
                                )
                                if err is not None:
                                    result = err

                            if result is None:
                                target_tree_res = _git_cmd(
                                    ["git", "rev-parse", "--verify", f"{target_before}^{{tree}}"],
                                    cwd=str(repo), capture_output=True, text=True,
                                )
                                if target_tree_res.returncode != 0:
                                    detail = (
                                        target_tree_res.stderr.strip()
                                        or target_tree_res.stdout.strip()
                                        or f"exit {target_tree_res.returncode}"
                                    )
                                    result = {"ok": False, "error": f"cannot resolve target tree: {detail}"}
                                else:
                                    target_tree = target_tree_res.stdout.strip()

                            if result is None and owner is not None:
                                merge_cwd = str(owner)
                                target_head = _git_cmd(
                                    ["git", "symbolic-ref", "--short", "HEAD"],
                                    cwd=merge_cwd, capture_output=True, text=True,
                                )
                                if (
                                    target_head.returncode != 0
                                    or target_head.stdout.strip() != target_branch
                                ):
                                    actual = target_head.stdout.strip() or "detached"
                                    result = {
                                        "ok": False,
                                        "error": (
                                            f"target checkout moved from "
                                            f"'{target_branch}' to '{actual}'"
                                        ),
                                    }
                                else:
                                    try:
                                        overlap = _target_dirty_overlap(
                                            owner, target_before, worker_head,
                                            expected_tree=expected_tree,
                                        )
                                    except RuntimeError as e:
                                        result = {"ok": False, "error": str(e)}
                                    else:
                                        target_unrelated_dirty_count = overlap["unrelated_count"]
                                        overlapping = overlap["overlapping"]
                                        if overlapping:
                                            suffix = (
                                                f", +{len(overlapping) - 10} more"
                                                if len(overlapping) > 10 else ""
                                            )
                                            result = {
                                                "ok": False,
                                                "code": "TARGET_DIRTY",
                                                "overlapping_paths": overlapping,
                                                "error": (
                                                    f"target working tree is dirty at '{owner.resolve()}' "
                                                    f"({len(overlapping)} file(s): "
                                                    f"{', '.join(overlapping[:10])}{suffix}) — commit or discard first"
                                                    + _sparse_hidden_hint(owner, overlapping)
                                                ),
                                            }
                            elif result is None:
                                target_unrelated_dirty_count = 0

                            if result is None and expected_target_head:
                                current_target = _inspect_branch_ref(repo, target_branch)
                                target_recheck = {
                                    "expected": expected_target_head,
                                    "actual": current_target or "",
                                    "matched": current_target == expected_target_head,
                                }
                                if not target_recheck["matched"]:
                                    result = {
                                        "ok": False,
                                        "code": "TARGET_HEAD_CHANGED",
                                        "error": "target branch moved after merge precheck",
                                        "target_recheck": target_recheck,
                                    }

                            if result is None and prepare is not None:
                                # Последний момент под repo-локом, когда
                                # рефы ещё не тронуты: журнал обязан лечь
                                # ДО мутации, иначе восстанавливать нечем.
                                try:
                                    prepare(target_before, expected_tree)
                                except Exception as prepare_error:
                                    result = {
                                        "ok": False,
                                        "error": (
                                            "merge journal could not be prepared "
                                            "before Git: "
                                            f"{type(prepare_error).__name__}: "
                                            f"{prepare_error}"
                                        ),
                                    }
                                    logger.error(
                                        "merge preparation failed for %s: %s",
                                        branch, result["error"],
                                    )

                            if result is None and expected_tree == target_tree:
                                result = {
                                    "ok": True,
                                    "commits_merged": 0,
                                    "branch": branch,
                                    "merged_commits": {},
                                }

                            if result is None:
                                commit_msg = (
                                    prepared_squash_message
                                    or _build_squash_message(
                                        branch, messages, acceptance_note, **proof_kwargs,
                                    )
                                )
                                reflog_msg = f"merge: {commit_msg.splitlines()[0]}" if commit_msg else f"merge: {branch}"
                                if owner is None:
                                    # Case A: target branch not checked out anywhere —
                                    # commit-tree + atomic update-ref, zero checkout/worktree mutations.
                                    commit = _git_cmd(
                                        ["git", "commit-tree", expected_tree, "-p", target_before, "-F", "-"],
                                        input=commit_msg, cwd=str(repo),
                                        capture_output=True, text=True,
                                    )
                                    if commit.returncode != 0:
                                        detail = "\n".join(
                                            part for part in (commit.stdout.strip(), commit.stderr.strip()) if part
                                        ) or f"git commit-tree exit code {commit.returncode}"
                                        result = {"ok": False, "error": f"squash commit failed: {detail}"}
                                    else:
                                        new_commit = commit.stdout.strip()
                                        mutation_started = True
                                        updated = _git_cmd(
                                            [
                                                "git", "update-ref", "-m", reflog_msg,
                                                f"refs/heads/{target_branch}", new_commit, target_before,
                                            ],
                                            cwd=str(repo), capture_output=True, text=True,
                                        )
                                        if updated.returncode != 0:
                                            detail = (
                                                updated.stderr.strip()
                                                or updated.stdout.strip()
                                                or f"git update-ref exit code {updated.returncode}"
                                            )
                                            result = {"ok": False, "error": f"target ref update failed: {detail}"}
                                        else:
                                            merged_commits = _parse_merged_commits(
                                                str(repo), target_before, head_ref=new_commit,
                                            )
                                            result = {
                                                "ok": True,
                                                "commits_merged": commits_merged,
                                                "branch": branch,
                                                "merged_commits": merged_commits,
                                            }
                                            if unrelated:
                                                result["strategy"] = "cherry-pick"
                                else:
                                    # Case B: target branch is checked out in ``owner``.
                                    pre_status = _worktree_status(merge_cwd, nul=True)
                                    if pre_status.returncode != 0:
                                        detail = pre_status.stderr.strip() or pre_status.stdout.strip()
                                        result = {
                                            "ok": False,
                                            "error": f"cannot inspect target working tree: {detail}",
                                        }
                                    else:
                                        pre_merge_status = pre_status.stdout
                                        hook_error = _run_pre_commit_hook(owner, expected_tree)
                                        if hook_error is not None:
                                            mutation_started = True
                                            result = {"ok": False, "error": hook_error}
                                        else:
                                            commit = _git_cmd(
                                                ["git", "commit-tree", expected_tree, "-p", target_before, "-F", "-"],
                                                input=commit_msg, cwd=merge_cwd,
                                                capture_output=True, text=True,
                                            )
                                            if commit.returncode != 0:
                                                detail = "\n".join(
                                                    part for part in (commit.stdout.strip(), commit.stderr.strip()) if part
                                                ) or f"git commit-tree exit code {commit.returncode}"
                                                result = {"ok": False, "error": f"squash commit failed: {detail}"}
                                            else:
                                                new_commit = commit.stdout.strip()
                                                mutation_started = True
                                                read_tree = _git_cmd(
                                                    ["git", "read-tree", "-m", "-u", target_before, new_commit],
                                                    cwd=merge_cwd, capture_output=True, text=True,
                                                )
                                                if read_tree.returncode != 0:
                                                    detail = (
                                                        read_tree.stderr.strip()
                                                        or read_tree.stdout.strip()
                                                        or f"git read-tree exit code {read_tree.returncode}"
                                                    )
                                                    result = {
                                                        "ok": False,
                                                        "error": f"target working tree update failed: {detail}",
                                                    }
                                                else:
                                                    updated = _git_cmd(
                                                        [
                                                            "git", "update-ref", "-m", reflog_msg,
                                                            f"refs/heads/{target_branch}", new_commit, target_before,
                                                        ],
                                                        cwd=merge_cwd, capture_output=True, text=True,
                                                    )
                                                    if updated.returncode != 0:
                                                        err = (
                                                            updated.stderr.strip()
                                                            or updated.stdout.strip()
                                                            or f"git update-ref exit code {updated.returncode}"
                                                        )
                                                        rb = _git_cmd(
                                                            ["git", "read-tree", "-m", "-u", new_commit, target_before],
                                                            cwd=merge_cwd, capture_output=True, text=True,
                                                        )
                                                        rb_status = _worktree_status(merge_cwd, nul=True)
                                                        rb_head = _git_cmd(
                                                            ["git", "rev-parse", "HEAD"],
                                                            cwd=merge_cwd, capture_output=True, text=True,
                                                        )
                                                        if (
                                                            rb.returncode != 0
                                                            or rb_status.returncode != 0
                                                            or rb_status.stdout != pre_merge_status
                                                            or rb_head.returncode != 0
                                                            or rb_head.stdout.strip() != target_before
                                                        ):
                                                            rb_detail = (
                                                                rb.stderr.strip()
                                                                or rb_status.stderr.strip()
                                                                or rb_head.stderr.strip()
                                                                or "target differs from pre-merge snapshot"
                                                            )
                                                            result = {
                                                                "ok": False,
                                                                "state": "rollback_failed",
                                                                "error": (
                                                                    f"target ref update failed: {err}; "
                                                                    f"rollback failed: {rb_detail}"
                                                                ),
                                                            }
                                                        else:
                                                            result = {
                                                                "ok": False,
                                                                "error": f"target ref update failed: {err}",
                                                            }
                                                    else:
                                                        merged_commits = _parse_merged_commits(
                                                            merge_cwd, target_before, head_ref=new_commit,
                                                        )
                                                        result = {
                                                            "ok": True,
                                                            "commits_merged": commits_merged,
                                                            "branch": branch,
                                                            "merged_commits": merged_commits,
                                                        }
                                                        if unrelated:
                                                            result["strategy"] = "cherry-pick"

                                if result and result.get("ok"):
                                    target_commit_succeeded = True
                                    reset_worker_pending = True
        finally:
            pass
        target_after_result = _git_cmd(
            ["git", "show-ref", "--verify", f"refs/heads/{target_branch}"],
            cwd=str(repo), capture_output=True, text=True,
        )
        if target_after_result.returncode == 0:
            target_after = target_after_result.stdout.split()[0]
        target_snapshot_known = target_after_result.returncode in (0, 1)

        if result is None:
            result = {"ok": False, "error": "merge produced no result"}
        target_changed = target_after != target_before
        rollback_verified = False
        if mutation_started and target_snapshot_known and not target_changed:
            if owner is None:
                rollback_verified = True
            elif merge_cwd and pre_merge_status is not None:
                final_target_status = _worktree_status(merge_cwd, nul=True)
                rollback_verified = (
                    final_target_status.returncode == 0
                    and final_target_status.stdout == pre_merge_status
                )

        prior_state = result.get("state")
        if not target_snapshot_known or (target_before and not target_after):
            result["ok"] = False
            state = "partial"
            commit_point = "unknown"
            result["error"] = result.get("error") or "cannot obtain final target snapshot"
        elif prior_state in {"restore_failed", "rollback_failed"}:
            result["ok"] = False
            state = "partial"
            commit_point = "unknown"
            result["error"] = result.get("error") or f"merge ended in {prior_state}"
        elif result.get("ok"):
            if target_changed:
                state = "merged"
                commit_point = "target_committed"
            else:
                result["ok"] = False
                result["code"] = "NO_COMMITS_MERGED"
                result["error"] = result.get("error") or "merge produced no new commits"
                state = "failed"
                commit_point = "not_reached"
        elif target_commit_succeeded and target_changed:
            state = "partial"
            commit_point = "target_committed"
            result["error"] = result.get("error") or "merge changed target before failing"
        elif result.get("conflicts"):
            state = "conflict"
            commit_point = "not_reached"
        elif mutation_started and not rollback_verified:
            state = "partial"
            commit_point = "unknown"
            result["error"] = result.get("error") or "merge rollback could not be verified"
        else:
            state = "failed"
            commit_point = "rolled_back" if mutation_started else "not_reached"
            result["error"] = result.get("error") or "merge failed without an error detail"
        from app.diff_budget import MAX_DIFF_INSERTIONS
        result.update(
            state=state,
            commit_point=commit_point,
            target_branch=target_branch,
            target_before=target_before,
            target_after=target_after,
            worker_branch=worker_branch,
            worker_head=worker_head,
            conflicts=result.get("conflicts", []),
            diff_insertions=diff_insertions,
            diff_excluded_insertions=diff_excluded_insertions,
            diff_budget_limit=MAX_DIFF_INSERTIONS,
            diff_budget_waived=bool(waive_diff_budget),
            diff_budget_waived_by=waived_by if waive_diff_budget else "",
        )
        if target_unrelated_dirty_count is not None:
            result["target_unrelated_dirty_count"] = target_unrelated_dirty_count
        if expected_target_head:
            result["target_recheck"] = target_recheck or {
                "expected": expected_target_head,
                "actual": target_before,
                "matched": target_before == expected_target_head,
            }
        if (
            result.get("ok")
            and commit_point == "target_committed"
            and commit_receipt is not None
        ):
            try:
                result["receipt"] = commit_receipt(dict(result))
            except Exception as error:
                result.update(
                    ok=False,
                    state="partial",
                    error=(
                        "verified merge receipt could not be persisted before "
                        f"worktree reset: {type(error).__name__}: {error}"
                    ),
                    receipt_error=f"{type(error).__name__}: {error}",
                )
        if reset_worker_pending and (
            commit_point != "target_committed"
            or commit_receipt is None
            or isinstance(result.get("receipt"), dict)
        ):
            _reset_worktree_to_ref(str(wt), target_branch, str(repo))
        return result


def _parse_merged_commits(
    repo: str, old_head: str, head_ref: str = "HEAD", *, strict: bool = False,
) -> dict[str, list[dict]]:
    log = _git_cmd(
        ["git", "log", f"{old_head}..{head_ref}", "--format=%H%x00%s%x00%ad", "--date=short"],
        cwd=repo, capture_output=True, text=True,
    )
    if log.returncode != 0 and strict:
        raise RuntimeError(f"commit history unavailable: {log.stderr.strip()}")
    if log.returncode != 0 or not log.stdout.strip():
        return {}

    by_par: dict[str, list[dict]] = {}
    for line in log.stdout.strip().splitlines():
        parts = line.split("\x00", 2)
        if len(parts) < 3:
            continue
        full_hash, message, date = parts
        short_hash = full_hash[:7]

        refs = _leading_task_refs(message)
        if not refs:
            continue

        stat = _git_cmd(
            ["git", "diff-tree", "--numstat", "--root", "-m", "--first-parent", full_hash],
            cwd=repo, capture_output=True, text=True,
        )
        if stat.returncode != 0 and strict:
            raise RuntimeError(f"commit statistics unavailable: {stat.stderr.strip()}")
        files_changed = insertions = deletions = 0
        for stat_line in (stat.stdout.strip().splitlines() if stat.returncode == 0 else []):
            stat_parts = stat_line.split("\t")
            if len(stat_parts) == 3:
                try:
                    ins = int(stat_parts[0]) if stat_parts[0] != "-" else 0
                    dels = int(stat_parts[1]) if stat_parts[1] != "-" else 0
                    insertions += ins
                    deletions += dels
                    files_changed += 1
                except ValueError:
                    continue

        commit = {
            "hash": short_hash,
            "message": message,
            "date": date,
            "files": files_changed,
            "insertions": insertions,
            "deletions": deletions,
        }
        for ref in refs:
            by_par.setdefault(ref, []).append(commit)

    return by_par


def _is_branch_checked_out_elsewhere(repo: str, branch: str, current_wt: Path) -> bool:
    wt_list = _git_cmd(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo, capture_output=True, text=True,
    )
    current_path = ""
    for line in wt_list.stdout.splitlines():
        if line.startswith("worktree "):
            current_path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            if current_path and Path(current_path).resolve() != current_wt:
                return True
    return False


def branch_content_status(worktree_path: str, base_ref: str) -> dict:
    wt = Path(worktree_path).absolute()
    git_kwargs = {
        "cwd": str(wt),
        "capture_output": True,
        "text": True,
        "timeout": 5,
    }
    try:
        bounded_git_env(worktree_path)
        ahead = _git_cmd(
            ["git", "rev-list", f"{base_ref}..HEAD", "--count"],
            **git_kwargs,
        )
        if ahead.returncode != 0:
            detail = ahead.stderr.strip() or ahead.stdout.strip() or f"exit code {ahead.returncode}"
            return {"error": f"git rev-list failed: {detail}"}
        raw_count = ahead.stdout.strip()
        if not raw_count.isdigit():
            return {"error": f"git rev-list returned invalid count: {raw_count!r}"}
        commits_ahead = int(raw_count)
        if commits_ahead == 0:
            return {
                "base_ref": base_ref,
                "commits_ahead": 0,
                "content_merged": True,
                "reason": "ancestor",
            }

        driver_config = _git_cmd(
            ["git", "config", "-z", "--name-only", "--get-regexp", r"^merge\..*\.driver$"],
            **git_kwargs,
        )
        if driver_config.returncode not in (0, 1):
            detail = (
                driver_config.stderr.strip()
                or driver_config.stdout.strip()
                or f"exit code {driver_config.returncode}"
            )
            return {"error": f"git config merge-driver check failed: {detail}"}
        driver_keys = []
        if driver_config.returncode == 0:
            driver_keys = list(dict.fromkeys(
                key for key in driver_config.stdout.split("\0") if key
            ))

        merge_env = bounded_git_env(wt)
        overrides = [
            ("merge.default", "text"),
            ("merge.renormalize", "false"),
            ("merge.union.driver", "false"),
        ]
        for driver_key in driver_keys:
            overrides.append((driver_key, "false"))
        for index, (key, value) in enumerate(overrides):
            merge_env[f"GIT_CONFIG_KEY_{index}"] = key
            merge_env[f"GIT_CONFIG_VALUE_{index}"] = value
        merge_env["GIT_CONFIG_COUNT"] = str(len(overrides))

        prospective = _git_cmd([
            "git",
            "merge-tree", "--write-tree", "--no-messages", base_ref, "HEAD",
        ], env=merge_env, **git_kwargs)
        if prospective.returncode == 1:
            return {
                "base_ref": base_ref,
                "commits_ahead": commits_ahead,
                "content_merged": False,
                "reason": "conflict",
            }
        if prospective.returncode != 0:
            detail = (
                prospective.stderr.strip()
                or prospective.stdout.strip()
                or f"exit code {prospective.returncode}"
            )
            return {"error": f"git merge-tree failed: {detail}"}

        result_lines = [
            line.strip() for line in prospective.stdout.splitlines() if line.strip()
        ]
        if len(result_lines) != 1:
            return {"error": "git merge-tree returned an invalid result tree"}

        base_tree = _git_cmd(
            ["git", "rev-parse", "--verify", f"{base_ref}^{{tree}}"],
            **git_kwargs,
        )
        if base_tree.returncode != 0:
            detail = (
                base_tree.stderr.strip()
                or base_tree.stdout.strip()
                or f"exit code {base_tree.returncode}"
            )
            return {"error": f"git rev-parse base tree failed: {detail}"}
        result_tree = _git_cmd(
            ["git", "rev-parse", "--verify", f"{result_lines[0]}^{{tree}}"],
            **git_kwargs,
        )
        if result_tree.returncode != 0:
            detail = (
                result_tree.stderr.strip()
                or result_tree.stdout.strip()
                or f"exit code {result_tree.returncode}"
            )
            return {"error": f"git merge-tree result validation failed: {detail}"}

        content_merged = result_tree.stdout.strip() == base_tree.stdout.strip()
        return {
            "base_ref": base_ref,
            "commits_ahead": commits_ahead,
            "content_merged": content_merged,
            "reason": "content-noop" if content_merged else "content-change",
        }
    except subprocess.TimeoutExpired as e:
        command = " ".join(str(part) for part in e.cmd)
        return {"error": f"{command} timed out"}
    except (OSError, WorktreeRemovalError) as e:
        return {"error": f"git content check failed: {type(e).__name__}: {e}"}


def promote_worktree_branch(
    worktree_path: str,
    new_branch: str,
    *,
    from_ref: str,
    expected_branch: str,
    expected_head: str,
) -> dict:
    """Rename taskless adhoc work without moving its committed HEAD."""
    wt = Path(worktree_path).absolute()
    repo = _resolve_repo(str(wt), str(wt))
    with repo_mutation_lock(repo):
        from_ref = resolve_base_branch(str(repo), from_ref)
        worker_name = new_branch.rsplit("/", 1)[-1]
        if (
            not expected_branch.startswith("adhoc-")
            or expected_branch.rsplit("/", 1)[-1] != worker_name
        ):
            return {
                "ok": False,
                "state": "not_taskless_adhoc",
                "error": f"branch '{expected_branch}' is not an adhoc branch for {worker_name}",
            }
        name_error = _branch_name_error(repo, new_branch)
        if name_error:
            return {
                "ok": False,
                "state": "invalid_target_branch",
                "error": f"invalid branch '{new_branch}': {name_error}",
            }
        status = _worktree_status(str(wt))
        if status.returncode != 0:
            detail = status.stderr.strip() or status.stdout.strip()
            return {"ok": False, "state": "git_status_failed", "error": detail}
        if status.stdout.strip():
            return {
                "ok": False,
                "state": "dirty_worktree",
                "error": "dirty working tree — commit or discard first",
            }
        try:
            actual_branch, actual_head = inspect_worktree_identity(str(wt))
        except RuntimeError as error:
            return {"ok": False, "state": "identity_unavailable", "error": str(error)}
        if actual_branch != expected_branch or actual_head != expected_head:
            return {
                "ok": False,
                "state": "identity_changed",
                "error": (
                    f"worker identity changed: expected {expected_branch}@{expected_head}, "
                    f"found {actual_branch}@{actual_head}"
                ),
                "branch": actual_branch,
                "head": actual_head,
            }
        try:
            target_head = _inspect_branch_ref(repo, new_branch)
        except RuntimeError as error:
            return {"ok": False, "state": "target_inspection_failed", "error": str(error)}
        if target_head is not None:
            return {
                "ok": False,
                "state": "target_branch_exists",
                "error": f"branch '{new_branch}' already exists at {target_head}",
                "branch": expected_branch,
                "head": expected_head,
            }
        content = branch_content_status(str(wt), from_ref)
        if content.get("error"):
            return {
                "ok": False,
                "state": "content_check_failed",
                "error": str(content["error"]),
                "branch": expected_branch,
                "head": expected_head,
            }
        if content.get("commits_ahead", 0) <= 0 or content.get("content_merged"):
            return {
                "ok": False,
                "state": "no_unmerged_work",
                "error": "current adhoc branch has no unmerged committed work to promote",
                "branch": expected_branch,
                "head": expected_head,
                "commits_ahead": content.get("commits_ahead", 0),
                "reason": content.get("reason", ""),
            }
        renamed = _git_cmd(
            ["git", "branch", "-m", new_branch], cwd=str(wt),
            capture_output=True, text=True,
        )
        if renamed.returncode != 0:
            detail = renamed.stderr.strip() or renamed.stdout.strip()
            return {
                "ok": False,
                "state": "promotion_failed",
                "error": f"branch promotion failed: {detail}",
                "branch": expected_branch,
                "head": expected_head,
            }
        try:
            promoted_branch, promoted_head = inspect_worktree_identity(str(wt))
            old_head = _inspect_branch_ref(repo, expected_branch)
            new_head = _inspect_branch_ref(repo, new_branch)
        except RuntimeError as error:
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": f"branch promoted but verification failed: {error}",
                "branch": new_branch,
                "head": expected_head,
            }
        if (
            promoted_branch != new_branch
            or promoted_head != expected_head
            or new_head != expected_head
            or old_head is not None
        ):
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": "branch promotion verification failed; promoted ref was preserved",
                "branch": promoted_branch,
                "head": promoted_head,
            }
        retarget_error = sparse_worktree.retarget(
            wt, sparse_worktree.task_id_from_branch(new_branch), _git_cmd, repo)
        if retarget_error:
            logger.warning("sparse rule of %s not retargeted to %s: %s", wt, new_branch, retarget_error)
        return {
            "ok": True,
            "state": "promoted_current_work",
            "previous_branch": expected_branch,
            "branch": new_branch,
            "head": expected_head,
            "commits_ahead": content["commits_ahead"],
            "reason": content["reason"],
        }


def rollback_promoted_worktree_branch(
    worktree_path: str,
    *,
    promoted_branch: str,
    previous_branch: str,
    expected_head: str,
) -> dict:
    """Undo only a promotion whose checked-out ref still owns the pinned HEAD."""
    wt = Path(worktree_path).absolute()
    repo = _resolve_repo(str(wt), str(wt))
    with repo_mutation_lock(repo):
        try:
            actual_branch, actual_head = inspect_worktree_identity(str(wt))
            previous_head = _inspect_branch_ref(repo, previous_branch)
        except RuntimeError as error:
            return {"ok": False, "state": "rollback_failed", "error": str(error)}
        if actual_branch == previous_branch and actual_head == expected_head:
            return {"ok": True, "state": "already_rolled_back", "branch": previous_branch,
                    "head": expected_head}
        if (
            actual_branch != promoted_branch
            or actual_head != expected_head
            or previous_head is not None
        ):
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": "promotion ownership changed; preserving all refs",
                "branch": actual_branch,
                "head": actual_head,
            }
        renamed = _git_cmd(
            ["git", "branch", "-m", previous_branch], cwd=str(wt),
            capture_output=True, text=True,
        )
        if renamed.returncode != 0:
            detail = renamed.stderr.strip() or renamed.stdout.strip()
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": f"promotion rollback failed: {detail}",
                "branch": promoted_branch,
                "head": expected_head,
            }
        try:
            actual_branch, actual_head = inspect_worktree_identity(str(wt))
        except RuntimeError as error:
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": f"promotion rollback verification failed: {error}",
                "branch": previous_branch,
                "head": expected_head,
            }
        if actual_branch != previous_branch or actual_head != expected_head:
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": "promotion rollback verification failed; current ref was preserved",
                "branch": actual_branch,
                "head": actual_head,
            }
        return {"ok": True, "state": "rolled_back", "branch": previous_branch,
                "head": expected_head}


def switch_worktree_branch(worktree_path: str, new_branch: str,
                           from_ref: str = "",
                           force: bool = False,
                           expect_absent: bool = False,
                           recreate_from_base: bool = False) -> dict:
    """expect_absent=True — вызывающий создаёт ЗАВЕДОМО новую ветку (авто-switch перед
    доставкой). Тогда существующая ветка того же имени — отказ, а не переиспользование:
    усыновление чужой истории должно быть невозможно, а не маловероятно (#27, E2).

    recreate_from_base=True — вызывающий ДОКАЗАЛ, что содержимое ветки уже в базе, и просит
    начать её заново от базы вместо слияния базы в неё (#61). Доказательство git выдать не
    может: сквош-мерж не сохраняет предка, а сравнение деревьев после доработки базы даёт
    конфликт. Поэтому решение принимает вызывающий (роут, у которого есть запись об операции
    мержа), а здесь только механизм."""
    wt = Path(worktree_path).absolute()
    repo = _resolve_repo(str(wt), str(wt))
    with repo_mutation_lock(repo):
        from_ref = resolve_base_branch(str(repo), from_ref)
        name_error = _branch_name_error(repo, new_branch)
        if name_error:
            return {"ok": False, "error": f"invalid branch '{new_branch}': {name_error}"}

        from app import hub_workspace

        try:
            inputs = hub_workspace.merge_inputs(wt, "HEAD", from_ref)
        except (hub_workspace.HubWorkspaceError, OSError, ValueError) as exc:
            return {"ok": False, "error": f"cannot preserve hub inputs: {exc}"}

        def switch_status():
            status = _worktree_status(str(wt))
            if status.returncode == 0 and inputs:
                try:
                    current = hub_workspace.merge_inputs(wt)
                    dirty = _clean_worktree_error(wt, "worker", hub_inputs=current)
                except (hub_workspace.HubWorkspaceError, OSError, ValueError) as exc:
                    status.returncode = 1
                    status.stderr = f"cannot preserve hub inputs: {exc}"
                else:
                    if dirty is None:
                        status.stdout = ""
            return status

        status = switch_status()
        if status.returncode != 0:
            detail = status.stderr.strip() or status.stdout.strip() or f"exit code {status.returncode}"
            return {"ok": False, "error": f"git status failed: {detail}"}
        if status.stdout.strip():
            dirty_lines = status.stdout.strip().splitlines()[:10]
            dirty_files = [l[3:] for l in dirty_lines]
            return {"ok": False, "error": f"dirty working tree ({len(dirty_lines)} file(s): {', '.join(dirty_files)}) — commit or discard first"}

        if not force:
            content_status = branch_content_status(str(wt), from_ref)
            if content_status.get("error"):
                return {
                    "ok": False,
                    "error": f"cannot verify current branch content against {from_ref}: {content_status['error']}",
                }
            if not content_status["content_merged"]:
                n = content_status["commits_ahead"]
                reason = content_status["reason"]
                return {
                    "ok": False,
                    "error": (
                        f"{n} commit(s) could not be verified in {from_ref} ({reason}) — "
                        "merge_worker first or pass force=True"
                    ),
                }

        original_branch_result = _git_cmd(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=str(wt), capture_output=True, text=True,
        )
        if original_branch_result.returncode == 0:
            original_branch = original_branch_result.stdout.strip()
        elif original_branch_result.returncode == 1:
            original_branch = ""
        else:
            detail = (
                original_branch_result.stderr.strip()
                or original_branch_result.stdout.strip()
                or f"exit {original_branch_result.returncode}"
            )
            return {"ok": False, "error": f"cannot inspect current branch: {detail}"}
        original_head_result = _git_cmd(
            ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True,
        )
        if original_head_result.returncode != 0:
            return {"ok": False, "error": f"cannot resolve current HEAD: {original_head_result.stderr.strip()}"}
        original_head = original_head_result.stdout.strip()

        try:
            target_head = _inspect_branch_ref(repo, new_branch)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        target_existed = target_head is not None
        target_created = False
        if inputs and target_head:
            try:
                hub_workspace.merge_inputs(wt, target_head)
            except (hub_workspace.HubWorkspaceError, OSError, ValueError) as exc:
                return {"ok": False, "error": f"cannot preserve hub inputs: {exc}"}
        if target_existed and _is_branch_checked_out_elsewhere(str(repo), new_branch, wt):
            return {"ok": False, "error": f"branch '{new_branch}' is checked out in another worktree"}
        if original_branch == new_branch:
            # Идемпотентный ремонт — успех, а не ошибка. Раньше система здесь запиралась:
            # git уже прав, ремонт отказывает именно поэтому, а из-за ok=False никто не
            # записывал наблюдаемую ветку в БД, и мерж падал на «session branch changed».
            # Но «уже там» не значит «с той же базы»: просьбу сменить базу молча не глотаем.
            try:
                requested_base = _resolve_commit_oid(repo, from_ref)
            except RuntimeError as e:
                return {"ok": False, "error": str(e)}
            contained = _git_cmd(
                ["git", "merge-base", "--is-ancestor", requested_base, original_head],
                cwd=str(wt), capture_output=True, text=True,
            )
            if contained.returncode == 0:
                return {
                    "ok": True, "state": "already_on_branch",
                    "branch": new_branch, "head": original_head,
                }
            return {
                "ok": False,
                "error": (
                    f"worker is already on branch '{new_branch}', but requested base "
                    f"'{from_ref}' is not merged into it"
                ),
            }

        # Второй слой (#27): вызывающий ждал свежую ветку, а имя занято — значит на нём
        # лежит ЧУЖАЯ история. Переселять на неё нельзя даже молча-успешно: новая работа
        # легла бы поверх старой, а мерж принёс бы в main обе. Показываем, чью работу
        # система отказалась усыновить, — имя, HEAD и дату последнего коммита.
        if expect_absent and target_existed:
            when = _git_cmd(
                ["git", "log", "-1", "--format=%cI", new_branch],
                cwd=str(repo), capture_output=True, text=True,
            )
            last = when.stdout.strip() if when.returncode == 0 else "дата недоступна"
            return {
                "ok": False,
                "state": "target_branch_exists",
                "error": (
                    f"branch '{new_branch}' already exists (HEAD {target_head}, last commit "
                    f"{last}) — refusing to adopt someone else's history; a fresh branch was expected"
                ),
            }

        if target_existed and recreate_from_base:
            # Начать ветку заново от базы: ровно то, что человек делает руками одной
            # командой, когда возврат на смерженную сквошем ветку упирается в конфликт.
            # Коммиты старой ветки при этом теряются — поэтому сюда пускает только
            # доказательство вызывающего, а не догадка.
            recreated = _git_cmd(
                ["git", "checkout", "-B", new_branch, from_ref],
                cwd=str(wt), capture_output=True, text=True,
            )
            if recreated.returncode != 0:
                detail = recreated.stderr.strip() or recreated.stdout.strip()
                return {"ok": False, "error": f"recreate from {from_ref} failed: {detail}"}
            head_now = _git_cmd(
                ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True,
            ).stdout.strip()
            return {
                "ok": True, "state": "recreated_from_base",
                "branch": new_branch, "head": head_now, "previous_head": target_head,
            }

        try:
            from_head = _resolve_commit_oid(repo, from_ref)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}

        def rollback(cause: str, conflicts: list[str] | None = None) -> dict:
            errors: list[str] = []
            merge_head = _git_cmd(
                ["git", "rev-parse", "--quiet", "--verify", "MERGE_HEAD"],
                cwd=str(wt), capture_output=True, text=True,
            )
            if merge_head.returncode == 0:
                abort = _git_cmd(
                    ["git", "merge", "--abort"], cwd=str(wt), capture_output=True, text=True,
                )
                if abort.returncode != 0:
                    errors.append(f"merge abort: {abort.stderr.strip() or abort.stdout.strip()}")

            if target_created:
                target_owner = _git_cmd(
                    ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                    cwd=str(wt), capture_output=True, text=True,
                )
                try:
                    target_now = _inspect_branch_ref(repo, new_branch)
                except RuntimeError as inspect_error:
                    target_now = None
                    errors.append(str(inspect_error))
                if (
                    not errors
                    and target_owner.returncode == 0
                    and target_owner.stdout.strip() == new_branch
                    and target_now == target_head
                ):
                    deleted = _git_cmd(
                        [
                            "git", "update-ref", "-d",
                            f"refs/heads/{new_branch}", target_head,
                        ],
                        cwd=str(repo), capture_output=True, text=True,
                    )
                    if deleted.returncode != 0:
                        errors.append(
                            "delete owned target ref: "
                            f"{deleted.stderr.strip() or deleted.stdout.strip()}"
                        )
                else:
                    errors.append(
                        f"created target ref ownership is uncertain; preserving {new_branch}"
                    )

            original_ref_matches = True
            if original_branch:
                original_ref = _git_cmd(
                    ["git", "rev-parse", f"refs/heads/{original_branch}"],
                    cwd=str(repo), capture_output=True, text=True,
                )
                original_ref_head = (
                    original_ref.stdout.strip() if original_ref.returncode == 0 else ""
                )
                original_ref_matches = original_ref_head == original_head
                if not original_ref_matches:
                    errors.append(
                        "original ref changed concurrently: "
                        f"{original_ref_head or 'missing'} (expected {original_head})"
                    )
                restore_checkout = _git_cmd(
                    ["git", "checkout", original_branch],
                    cwd=str(wt), capture_output=True, text=True,
                )
            else:
                restore_checkout = _git_cmd(
                    ["git", "checkout", "--detach", original_head],
                    cwd=str(wt), capture_output=True, text=True,
                )
            if restore_checkout.returncode != 0:
                errors.append(
                    "restore checkout: "
                    f"{restore_checkout.stderr.strip() or restore_checkout.stdout.strip()}"
                )

            if not original_branch or original_ref_matches:
                restore_head = _git_cmd(
                    ["git", "reset", "--hard", original_head],
                    cwd=str(wt), capture_output=True, text=True,
                )
                if restore_head.returncode != 0:
                    errors.append(
                        f"restore HEAD: {restore_head.stderr.strip() or restore_head.stdout.strip()}"
                    )

            if new_branch != original_branch:
                target_now = _git_cmd(
                    ["git", "show-ref", "--verify", f"refs/heads/{new_branch}"],
                    cwd=str(repo), capture_output=True, text=True,
                )
                target_now_head = (
                    target_now.stdout.split()[0] if target_now.returncode == 0 else ""
                )
                if target_created:
                    if target_now.returncode == 0:
                        errors.append(
                            f"created target ref remains at {target_now_head}"
                        )
                    elif target_now.returncode != 1:
                        errors.append(
                            "inspect created target ref: "
                            f"{target_now.stderr.strip() or target_now.stdout.strip()}"
                        )
                elif target_existed and (
                    target_now.returncode != 0 or target_now_head != target_head
                ):
                    errors.append(
                        "existing target ref changed concurrently: "
                        f"{target_now_head or 'missing'} (expected {target_head})"
                    )

            actual_branch_result = _git_cmd(
                ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                cwd=str(wt), capture_output=True, text=True,
            )
            actual_branch = (
                actual_branch_result.stdout.strip()
                if actual_branch_result.returncode == 0 else "HEAD"
            )
            actual_head_result = _git_cmd(
                ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True,
            )
            actual_head = (
                actual_head_result.stdout.strip()
                if actual_head_result.returncode == 0 else ""
            )
            final_status = switch_status()
            final_merge_head = _git_cmd(
                ["git", "rev-parse", "--quiet", "--verify", "MERGE_HEAD"],
                cwd=str(wt), capture_output=True, text=True,
            )
            expected_branch = original_branch or "HEAD"
            if actual_branch != expected_branch:
                errors.append(f"branch is {actual_branch}, expected {expected_branch}")
            if actual_head != original_head:
                errors.append(f"HEAD is {actual_head or 'unknown'}, expected {original_head}")
            if final_status.returncode != 0 or final_status.stdout.strip():
                detail = final_status.stderr.strip() or final_status.stdout.strip()
                errors.append(f"working tree not clean: {detail}")
            if final_merge_head.returncode == 0:
                errors.append("MERGE_HEAD still exists")

            target_after = _git_cmd(
                ["git", "show-ref", "--verify", f"refs/heads/{new_branch}"],
                cwd=str(repo), capture_output=True, text=True,
            )
            if target_existed:
                target_after_head = target_after.stdout.split()[0] if target_after.returncode == 0 else ""
                if target_after_head != target_head:
                    errors.append(
                        f"target ref is {target_after_head or 'missing'}, expected {target_head}"
                    )
            elif target_after.returncode == 0:
                errors.append("new target ref still exists")

            if errors:
                result = {
                    "ok": False,
                    "state": "rollback_failed",
                    "error": f"{cause}; rollback failed: {'; '.join(errors)}",
                    "actual_branch": actual_branch,
                    "actual_head": actual_head,
                }
                if conflicts:
                    result["conflicts"] = conflicts
                return result
            result = {"ok": False, "error": cause}
            if conflicts:
                result["conflicts"] = conflicts
            return result

        detach = _git_cmd(
            ["git", "checkout", "--detach", original_head],
            cwd=str(wt), capture_output=True, text=True,
        )
        if detach.returncode != 0:
            detail = detach.stderr.strip() or detach.stdout.strip()
            return rollback(f"detach current branch failed: {detail}")

        reset = _git_cmd(
            ["git", "reset", "--hard", from_head],
            cwd=str(wt), capture_output=True, text=True,
        )
        if reset.returncode != 0:
            detail = reset.stderr.strip() or reset.stdout.strip()
            return rollback(f"reset to {from_ref} failed: {detail}")

        if not target_existed:
            try:
                _create_branch_ref(repo, new_branch, from_head)
            except RuntimeError as e:
                return rollback(str(e))
            target_created = True
            target_head = from_head

        if target_existed:
            checkout = _git_cmd(
                ["git", "checkout", new_branch], cwd=str(wt), capture_output=True, text=True,
            )
            if checkout.returncode != 0:
                detail = checkout.stderr.strip() or checkout.stdout.strip()
                return rollback(f"checkout failed: {detail}")

            merge_main = _git_cmd(
                ["git", "merge", from_ref, "--no-edit"],
                cwd=str(wt), capture_output=True, text=True,
            )
            if merge_main.returncode != 0:
                conflict_files = []
                status_out = _git_cmd(
                    ["git", "diff", "--name-only", "--diff-filter=U"],
                    cwd=str(wt), capture_output=True, text=True,
                )
                if status_out.stdout.strip():
                    conflict_files = status_out.stdout.strip().splitlines()
                detail = merge_main.stderr.strip() or merge_main.stdout.strip()
                cause = f"merge with {from_ref} failed: {detail}"
                return rollback(cause, conflict_files)
        else:
            checkout = _git_cmd(
                ["git", "checkout", new_branch],
                cwd=str(wt), capture_output=True, text=True,
            )
            if checkout.returncode != 0:
                detail = checkout.stderr.strip() or checkout.stdout.strip()
                return rollback(f"branch create failed: {detail}")

        retarget_error = sparse_worktree.retarget(
            wt, sparse_worktree.task_id_from_branch(new_branch), _git_cmd, repo)
        if retarget_error:
            logger.warning("sparse rule of %s not retargeted to %s: %s", wt, new_branch, retarget_error)

        actual_branch_result = _git_cmd(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=str(wt), capture_output=True, text=True,
        )
        actual_head_result = _git_cmd(
            ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True,
        )
        final_status = switch_status()
        actual_branch = (
            actual_branch_result.stdout.strip()
            if actual_branch_result.returncode == 0 else "HEAD"
        )
        actual_head = (
            actual_head_result.stdout.strip() if actual_head_result.returncode == 0 else ""
        )
        if (
            actual_branch != new_branch
            or final_status.returncode != 0
            or bool(final_status.stdout.strip())
        ):
            detail = final_status.stderr.strip() or final_status.stdout.strip() or "state changed"
            return {
                "ok": False,
                "state": "rollback_failed",
                "error": f"switched worktree has inconsistent final state: {detail}",
                "actual_branch": actual_branch,
                "actual_head": actual_head,
            }
        return {"ok": True, "branch": new_branch}


def _processes_inside(path: Path) -> list[int]:
    """PIDs whose current directory is inside `path` (a live agent works there)."""
    inside = []
    prefix = str(path) + os.sep
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        if cwd == str(path) or cwd.startswith(prefix):
            inside.append(int(entry.name))
    return inside


def _dir_mb(path: Path) -> float:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return round(total / 1e6, 1)


def convert_worktree_to_sparse(
    worktree_path: str, worktree_cfg: "WorktreeCfg", *, apply: bool = False, allow_busy: bool = False,
) -> dict:
    """Move an existing full worktree onto the sparse rule without losing anything.

    Refuses (and changes nothing) when the tree has modified or untracked files, a merge/rebase/
    cherry-pick is in progress, or a process works inside it (unless `allow_busy`). Only tracked,
    committed files outside the cone leave the disk; untracked and ignored files stay, and the
    directories holding them are listed so nobody mistakes the leftovers for freed space.
    Dry run by default."""
    wt = Path(worktree_path).absolute()
    repo = _resolve_repo(str(wt), str(wt))
    rule = sparse_worktree.resolve_rule(worktree_cfg.sparse, repo)
    if rule is None:
        return {"state": "skipped", "reason": "sparse rule is off for this project"}
    if sparse_worktree.is_orchestra_sparse(wt, _git_cmd):
        return {"state": "skipped", "reason": "already sparse"}
    status = _worktree_status(str(wt))
    if status.returncode != 0:
        return {"state": "refused", "reason": f"git status failed: {status.stderr.strip()}"}
    if status.stdout.strip():
        lines = status.stdout.strip().splitlines()
        return {"state": "refused", "reason": f"{len(lines)} modified or untracked path(s): "
                + ", ".join(line[3:] for line in lines[:8])}
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        found = _git_cmd(["git", "rev-parse", "--git-path", marker], cwd=str(wt),
                         capture_output=True, text=True).stdout.strip()
        found_path = Path(found) if os.path.isabs(found) else wt / found
        if found and found_path.exists():
            return {"state": "refused", "reason": f"{marker} in progress"}
    busy = _processes_inside(wt)
    if busy and not allow_busy:
        return {"state": "refused", "reason": f"process(es) work inside: {busy[:5]}"}
    branch = _git_cmd(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=str(wt),
                      capture_output=True, text=True).stdout.strip()
    task_id = sparse_worktree.task_id_from_branch(branch)
    present_mb = {d.strip("/"): _dir_mb(wt / d.strip("/")) for d in rule.exclude if (wt / d.strip("/")).is_dir()}
    result = {"branch": branch, "task_id": task_id, "excluded_mb_on_disk": present_mb}
    if not apply:
        return {"state": "would_convert", **result}
    with repo_mutation_lock(repo):
        patterns = sparse_worktree.build_patterns(rule, task_id, _git_cmd, repo, "HEAD")
        error = sparse_worktree.apply_patterns(wt, patterns, _git_cmd)
        if error:
            _git_cmd(["git", "sparse-checkout", "disable"], cwd=str(wt), capture_output=True, text=True)
            return {"state": "failed", "reason": error, **result}
    after = _worktree_status(str(wt))
    left = {d.strip("/"): _dir_mb(wt / d.strip("/")) for d in rule.exclude if (wt / d.strip("/")).is_dir()}
    return {"state": "converted", "status_clean": not after.returncode and not after.stdout.strip(),
            "left_on_disk_mb": left, **result}


def _present(path: Path) -> bool:
    """Only ENOENT is absence. A dangling symlink or permission error is not."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _check_removal_path(wt: Path) -> None:
    if not wt.is_absolute() or ".." in wt.parts or wt == wt.parent:
        raise WorktreeRemovalError(f"invalid worktree path: {wt}")
    for part in reversed((wt, *wt.parents)):
        if _present(part) and not stat.S_ISDIR(part.lstat().st_mode):
            raise WorktreeRemovalError(f"symlink or non-directory in worktree path: {part}")


def _verify_linked(repo: Path, wt: Path, expected_branch: str = "") -> Path:
    _check_removal_path(wt)
    marker = wt / ".git"
    if not stat.S_ISREG(marker.lstat().st_mode):
        raise WorktreeRemovalError(f"expected linked worktree .git file at {wt}")
    admin = _linked_admin(wt)
    if admin.parent != repo / ".git" / "worktrees" or validate_repo_root(str(wt)) != repo:
        raise WorktreeRemovalError(f"worktree repository mismatch for {wt}")
    if _present(admin / "locked"):
        raise WorktreeRemovalError(f"cannot remove a locked working tree: {wt}")
    if expected_branch:
        branch = _git_cmd(["git", "symbolic-ref", "--quiet", "HEAD"],
                          cwd=str(wt), capture_output=True, text=True)
        if branch.returncode or branch.stdout.strip() != f"refs/heads/{expected_branch}":
            raise WorktreeRemovalError(f"worker branch mismatch for {wt}")
    return admin


def _remove_linked_locked(repo: Path, wt: Path, expected_branch: str = "") -> subprocess.CompletedProcess:
    """Common removal path under repo_mutation_lock, including spawn rollback.

    Return failures to the rollback caller so it can restore a just-deleted ref.
    """
    from app.worktree_dirs import ensure_owner_tree

    args = ["git", "worktree", "remove", str(wt), "--force"]
    try:
        original = wt.lstat()
        admin = _verify_linked(repo, wt, expected_branch)
        ensure_owner_tree(wt)
        if not os.path.samestat(original, wt.lstat()) or _verify_linked(repo, wt, expected_branch) != admin:
            raise WorktreeRemovalError(f"worktree changed during removal: {wt}")
        result = _git_cmd(args, cwd=str(repo), capture_output=True, text=True)
        if _present(wt) or _worktree_registered(repo, wt):
            if result.returncode:
                return result
            raise WorktreeRemovalError(f"worktree remains on disk or registered: {wt}")
        # A concurrent Git removal can win between verification and execution.
        return subprocess.CompletedProcess(args, 0, result.stdout, result.stderr)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return subprocess.CompletedProcess(args, 1, "", str(error))


def _check_deregistered(repo: Path, wt: Path, expected_branch: str = "") -> None:
    if _present(wt / ".git"):
        raise WorktreeRemovalError(f"unexpected .git in worktree residue: {wt}")
    if expected_branch and (
        _branch_name_error(repo, expected_branch) or not _inspect_branch_ref(repo, expected_branch)
    ):
        raise WorktreeRemovalError(f"cannot verify retained worker branch: {expected_branch}")
    for path in _registered_paths(repo, unused_branch=expected_branch):
        real = path.resolve()
        if real == wt or wt in real.parents or (real != repo and real in wt.parents):
            raise WorktreeRemovalError(f"worktree still registered at {path}")


def _residue_names(fd: int) -> set[str]:
    reader = os.open(".", os.O_DIRECTORY | os.O_RDONLY, dir_fd=fd)
    try:
        return set(os.listdir(reader))
    finally:
        os.close(reader)


def _check_residue_entry(previous: os.stat_result, current: os.stat_result, path: Path) -> None:
    if not os.path.samestat(previous, current) or (
        not stat.S_ISDIR(current.st_mode) and (
            previous.st_ctime_ns != current.st_ctime_ns or previous.st_mtime_ns != current.st_mtime_ns
            or previous.st_size != current.st_size or current.st_nlink != previous.st_nlink
        )
    ):
        raise WorktreeRemovalError(f"entry changed: {path}")


def _remove_residue_locked(repo: Path, wt: Path, expected_branch: str, *,
                           head: str | None = None,
                           verify_residue: Callable[[], str | None] | None = None) -> None:
    """Delete only the inspected entries. Never recursively erase a replacement."""
    from app.worktree_dirs import temporary_owner_access, workspace_directory, workspace_subdirectory

    _check_deregistered(repo, wt, expected_branch)
    # Different repositories can share the same truncated worktree slug.
    if not expected_branch:
        raise WorktreeRemovalError(f"expected worker branch required for worktree residue: {wt}")
    with workspace_directory(wt, repair=head is None) as root_fd, ExitStack() as permissions:
        # Scan before unlinking anything. Repair one directory at a time so
        # we never enter a nested .git, follow links or cross a bind mount.
        entries = []
        pending = [Path(".")]
        while pending:
            directory = pending.pop()
            with workspace_subdirectory(root_fd, directory, repair=head is None) as fd:
                if head:
                    permissions.enter_context(temporary_owner_access(fd))
                names = _residue_names(fd)
                if ".git" in names or {"HEAD", "objects", "refs"} <= names:
                    raise WorktreeRemovalError(f"nested Git repository in {wt / directory}")
                children = {name: os.stat(name, dir_fd=fd, follow_symlinks=False) for name in names}
                entries.append((directory, os.fstat(fd), children))
                pending.extend(directory / name for name, info in children.items()
                               if stat.S_ISDIR(info.st_mode))

        if head:
            from app.worktree_owner import verify_spawn_residue

            verify_spawn_residue(repo, head, root_fd, entries)
            if not verify_residue or verify_residue() != head:
                raise WorktreeRemovalError("legacy worker ownership changed during inspection")
        _check_deregistered(repo, wt, expected_branch)
        _check_removal_path(wt)
        if not os.path.samestat(os.fstat(root_fd), wt.lstat()):
            raise WorktreeRemovalError(f"worktree residue changed: {wt}")
        if head:
            # Validate the whole snapshot before deleting even the first file.
            for directory, expected, children in entries:
                with workspace_subdirectory(root_fd, directory) as fd:
                    if not os.path.samestat(os.fstat(fd), expected) or _residue_names(fd) != children.keys():
                        raise WorktreeRemovalError(f"directory changed: {wt / directory}")
                    for name, previous in children.items():
                        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        _check_residue_entry(previous, current, wt / directory / name)
        # A new child will block rmdir, never become a deletion candidate.
        for directory, expected, children in reversed(entries):
            with workspace_subdirectory(root_fd, directory) as fd:
                if not os.path.samestat(os.fstat(fd), expected):
                    raise WorktreeRemovalError(f"directory changed: {wt / directory}")
                if head and _residue_names(fd) != children.keys():
                    raise WorktreeRemovalError(f"directory contents changed: {wt / directory}")
                for name, previous in children.items():
                    current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if head:
                        _check_residue_entry(previous, current, wt / directory / name)
                    elif not os.path.samestat(previous, current):
                        raise WorktreeRemovalError(f"entry changed: {wt / directory / name}")
                    if stat.S_ISDIR(current.st_mode):
                        os.rmdir(name, dir_fd=fd)
                    else:
                        os.unlink(name, dir_fd=fd)
        if not os.path.samestat(os.fstat(root_fd), wt.lstat()):
            raise WorktreeRemovalError(f"worktree residue changed: {wt}")
        wt.rmdir()


def remove_worktree(repo_path: str, worktree_path: str, *, force: bool = False,
                    worker_name: str = "", expected_branch: str = "",
                    verify_residue: Callable[[], str | None] | None = None) -> None:
    """Remove a verified linked tree or explicitly authorized managed residue.

    The session owner checks other live claims. A legacy caller can pass a
    different project scope for a linked checkout, never for orphan recovery.
    """
    wt = Path(worktree_path)
    try:
        _check_removal_path(wt)
        if not _present(wt):
            if repo_path and _present(Path(repo_path) / ".git"):
                repo = validate_repo_root(repo_path)
                with repo_mutation_lock(repo):
                    _check_deregistered(repo, wt)
                    if _present(wt):
                        raise WorktreeRemovalError(f"worktree reappeared: {wt}")
            return
        original = wt.lstat()
        linked = _present(wt / ".git")
        if verify_residue and linked:
            raise WorktreeRemovalError("legacy worktree registration changed during removal")
        if linked:
            if not stat.S_ISREG((wt / ".git").lstat().st_mode):
                raise WorktreeRemovalError(f"expected linked worktree .git file at {wt}")
            repo = _linked_admin(wt).parent.parent.parent
            if worker_name and validate_repo_root(repo_path) != repo:
                raise WorktreeRemovalError(f"worker repository mismatch for {wt}")
        else:
            if not force or not worker_name or worker_name != wt.name:
                raise WorktreeRemovalError(f"missing worktree .git at {wt}")
            repo = Path(repo_path)
            _check_removal_path(repo)
            bounded_git_env(repo)
            if validate_repo_root(str(repo)) != repo or repo == wt or wt in repo.parents:
                raise WorktreeRemovalError(f"independent primary repository required for {wt}")
            slug = _slugify(str(repo))
            if not slug or wt != WORKTREE_ROOT / slug / worker_name:
                raise WorktreeRemovalError(f"unverified worktree residue path: {wt}")

        lock = repo_mutation_lock(repo, require_existing=True) if verify_residue else repo_mutation_lock(repo)
        with lock:
            head = verify_residue() if verify_residue else None
            _check_removal_path(wt)
            if not _present(wt):
                _check_deregistered(repo, wt)
                return
            if not os.path.samestat(original, wt.lstat()):
                raise WorktreeRemovalError(f"worktree changed while waiting for removal: {wt}")
            if linked:
                result = _remove_linked_locked(repo, wt, expected_branch)
                if result.returncode:
                    detail = result.stderr.strip() or result.stdout.strip()
                    raise WorktreeRemovalError(f"git worktree remove failed for {wt}: {detail}")
            else:
                _remove_residue_locked(repo, wt, expected_branch, head=head, verify_residue=verify_residue)
    except WorktreeRemovalError:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise WorktreeRemovalError(f"cannot safely remove worktree {wt}: {error}") from error


def cleanup_stale_worktrees() -> list[str]:
    """Remove working copies that no live session claims.

    Two safety catches, both required. This function deletes other agents' work, and it
    reads the roster from whatever database the process happens to point at — on 2026-08-03
    a pytest run in the main checkout combined an empty temporary DB with the real
    WORKTREE_ROOT and wiped every clean worktree of every project (.orchestra/tasks/62).

    1. An EMPTY roster means the roster is wrong, not that every working copy is dead.
    2. A directory named after a live session is never deleted, even when the recorded path
       disagrees — a path mismatch is a reason to look, not to erase.
    """
    from app.db import get_all_sessions
    if not WORKTREE_ROOT.is_dir():
        return []

    sessions = get_all_sessions()  # non-archived only
    alive_paths: set[str] = set()
    live_names: set[str] = set()
    for s in sessions:
        wt = s.get("worktree_path")
        if wt:
            alive_paths.add(str(Path(wt).resolve()))
            live_names.add(Path(wt).name)
        if s.get("name"):
            live_names.add(s["name"])

    if not alive_paths:
        logger.warning(
            "worktree cleanup has no live session paths; non-workflow worktrees will be left "
            f"untouched under {WORKTREE_ROOT}"
        )

    removed: list[str] = []
    for repo_dir in WORKTREE_ROOT.iterdir():
        if repo_dir.is_symlink() or not repo_dir.is_dir():
            continue
        for wt_dir in repo_dir.iterdir():
            if wt_dir.is_symlink() or not wt_dir.is_dir():
                continue
            if str(wt_dir.resolve()) in alive_paths:
                continue
            if wt_dir.name in live_names:
                logger.warning(
                    f"stale worktree kept: {wt_dir} carries the name of a live session, but "
                    "no session records this path. Paths disagree — that is a reason to look, "
                    "not to delete someone's work"
                )
                continue
            if not alive_paths and not wt_dir.name.startswith("wf-"):
                continue
            if wt_dir.name.startswith("wf-"):
                git_file = wt_dir / ".git"
                if not (git_file.exists() and git_file.is_file()):
                    continue
                run_state = _lock_inactive_workflow_worktree_run(wt_dir.name)
                if run_state is None:
                    logger.warning(
                        f"workflow worktree kept (run ownership unknown): {wt_dir}"
                    )
                    continue
                run_dir, run_lock_fd = run_state
                try:
                    _snapshot_orphaned_worktree(
                        wt_dir, run_dir / "orphaned-workspaces" / wt_dir.name
                    )
                    remove_worktree(str(wt_dir), str(wt_dir))
                    if wt_dir.exists():
                        logger.warning(
                            f"stale workflow worktree cleanup left path in place: {wt_dir}"
                        )
                        continue
                    removed.append(str(wt_dir))
                    logger.warning(f"stale workflow worktree removed: {wt_dir}")
                except Exception as e:
                    logger.warning(f"stale workflow worktree cleanup failed for {wt_dir}: {e}")
                finally:
                    os.close(run_lock_fd)
                continue
            git_file = wt_dir / ".git"
            if not (git_file.exists() and git_file.is_file()):
                continue
            dirty = _worktree_status(str(wt_dir))
            if dirty.returncode != 0 or dirty.stdout.strip():
                logger.info(f"stale worktree skipped (dirty): {wt_dir}")
                continue
            try:
                remove_worktree(str(wt_dir), str(wt_dir))
                if wt_dir.exists():
                    logger.warning(
                        f"stale worktree cleanup left path in place: {wt_dir}"
                    )
                    continue
                removed.append(str(wt_dir))
                # WARNING, not INFO: erasing a working copy is never routine, and INFO from
                # app.* modules was invisible in journald until this task fixed the handler.
                logger.warning(f"stale worktree removed: {wt_dir}")
            except Exception as e:
                logger.warning(f"stale worktree cleanup failed for {wt_dir}: {e}")

        if repo_dir.is_dir() and not any(repo_dir.iterdir()):
            try:
                repo_dir.rmdir()
                logger.info(f"empty repo dir removed: {repo_dir}")
            except Exception as e:
                logger.warning(f"empty repo dir cleanup failed ({repo_dir}): {e}")

    return removed


def _lock_inactive_workflow_worktree_run(
    worktree_name: str,
) -> tuple[Path, int] | None:
    """Hold the matching run lock while removing an orphan; None means active or unknown."""
    matching_runs: list[Path] = []
    try:
        for run_dir in WORKFLOW_RUN_ROOT.iterdir():
            if run_dir.is_dir() and worktree_name.startswith(f"wf-{run_dir.name[:24]}-"):
                matching_runs.append(run_dir)
    except OSError:
        return None
    if len(matching_runs) != 1:
        return None

    run_dir = matching_runs[0]
    try:
        fd = os.open(run_dir / ".run.lock", os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        return None
    return run_dir, fd


def _snapshot_orphaned_worktree(worktree: Path, archive: Path) -> None:
    changed = _git_cmd(
        ["git", "diff", "--name-only", "-z", "HEAD", "--"],
        cwd=str(worktree), capture_output=True,
    )
    untracked = _git_cmd(
        ["git", "ls-files", "-m", "-o", "--exclude-standard", "-z"],
        cwd=str(worktree), capture_output=True,
    )
    ignored = _git_cmd(
        ["git", "ls-files", "-o", "-i", "--exclude-standard", "-z"],
        cwd=str(worktree), capture_output=True,
    )
    if changed.returncode != 0 or untracked.returncode != 0 or ignored.returncode != 0:
        raise RuntimeError("could not enumerate orphaned workflow changes")
    private = {
        ".git", ".env", ".mcp.json", ".claude", ".codex", ".wf-mcp.json",
        ".pytest_cache", "__pycache__",
    }
    rebuildable = {
        ".venv", "venv", "node_modules", ".cache", ".mypy_cache", ".ruff_cache",
    }
    names: set[str] = set()
    excluded: set[str] = set()
    checked_pyvenv: dict[Path, bool] = {}
    root = worktree.resolve()
    for raw_name in (
        changed.stdout.split(b"\0")
        + untracked.stdout.split(b"\0")
        + ignored.stdout.split(b"\0")
    ):
        if not raw_name:
            continue
        name = os.fsdecode(raw_name)
        if name == "AGENTS.md" or any(part in private for part in Path(name).parts):
            continue
        parts = Path(name).parts
        rebuildable_prefix = next(
            (
                Path(*parts[:index + 1]).as_posix()
                for index, part in enumerate(parts)
                if part in rebuildable
            ),
            None,
        )
        if rebuildable_prefix is not None:
            excluded.add(rebuildable_prefix)
            continue
        for depth in range(len(parts)):
            relative_dir = Path(*parts[:depth])
            directory = root / relative_dir
            has_pyvenv = checked_pyvenv.get(directory)
            if has_pyvenv is None:
                has_pyvenv = (directory / "pyvenv.cfg").is_file()
                checked_pyvenv[directory] = has_pyvenv
            if has_pyvenv:
                excluded.add(relative_dir.as_posix() or ".")
                break
        else:
            names.add(name)
    names = sorted(names)
    excluded = sorted(excluded)
    if not names and not excluded:
        return
    archive.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    deleted: list[str] = []
    root = worktree.resolve()
    for name in names:
        source = (worktree / name).resolve()
        if source != root and root not in source.parents:
            raise ValueError(f"workflow output escapes worktree: {name}")
        if not source.is_file():
            deleted.append(name)
            continue
        target = archive / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied.append(name)
    (archive / "workspace.json").write_text(
        json.dumps(
            {"copied": copied, "deleted": deleted, "excluded": excluded},
            ensure_ascii=False,
        )
    )


def parse_owned_dirs(raw) -> list[str]:
    """Normalize owned_dirs from any source (JSON string, list, None). Bad input → []."""
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for d in raw:
        if not isinstance(d, str):
            continue
        p = d.strip().strip("/")
        if p and p not in out:
            out.append(p)
    return out


def dirs_overlap(a: list[str], b: list[str]) -> list[str]:
    """Return overlapping dirs (prefix-aware): app/api conflicts with app/api/v1."""
    hits = []
    for x in a:
        for y in b:
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                hits.append(x if len(x) >= len(y) else y)
    return sorted(set(hits))


def simulate_conflict(repo_path: str, branch_a: str, branch_b: str) -> dict:
    """Dry-run merge of two existing branches. {ok:True, conflicts:[...]} = simulation ran.
    {ok:False, error} = couldn't run (missing branch / unrelated histories)."""
    repo = _resolve_repo(repo_path, repo_path)
    for ref in (branch_a, branch_b):
        v = _git_cmd(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=str(repo), capture_output=True, text=True,
        )
        if v.returncode != 0:
            return {"ok": False, "error": f"branch '{ref}' not found"}
    mb = _git_cmd(
        ["git", "merge-base", branch_a, branch_b],
        cwd=str(repo), capture_output=True, text=True,
    )
    if mb.returncode != 0:
        return {"ok": False, "error": "unrelated histories — cannot simulate"}
    r = _git_cmd(
        ["git", "merge-tree", "--write-tree", branch_a, branch_b],
        cwd=str(repo), capture_output=True, text=True,
    )
    if r.returncode == 0:
        return {"ok": True, "conflicts": []}
    conflicts = []
    for line in r.stdout.splitlines():
        if not line.startswith("CONFLICT"):
            continue
        m = re.search(r"Merge conflict in (.+)$", line)
        if not m:
            m = re.search(r"CONFLICT \([^)]+\): (\S+) ", line)
        if m:
            path = m.group(1).strip()
            if path not in conflicts:
                conflicts.append(path)
    if conflicts:
        return {"ok": True, "conflicts": conflicts}
    return {"ok": False, "error": (r.stderr.strip() or r.stdout.strip() or "merge-tree failed")}


def wip_readiness(worktree_path, base_ref, status, snapshot):
    actions = []
    worker_dirty = bool(snapshot["uncommitted"]) if "uncommitted" in snapshot else None
    target_dirty = worker_head = target_head = target_unrelated_dirty_count = None
    try:
        bounded_git_env(worktree_path)
        worker_head = _resolve_commit_oid(Path(worktree_path), "HEAD")
        target_head = _resolve_commit_oid(Path(worktree_path), f"refs/heads/{base_ref}")
        owner = _branch_worktree_path(worktree_path, base_ref)
        if owner is None:
            target_dirty = False
            target_unrelated_dirty_count = 0
        else:
            overlap = _target_dirty_overlap(owner, target_head, worker_head)
            target_dirty = bool(overlap["overlapping"])
            target_unrelated_dirty_count = overlap["unrelated_count"]
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    if None in (worker_dirty, worker_head, target_head, target_dirty) or snapshot.get("error"):
        actions.append("RECHECK_WIP")
    if target_dirty:
        actions.append("CLEAN_TARGET_THEN_NEW_OPERATION")
    if worker_dirty:
        actions.append("COMMIT_WORKER_THEN_NEW_OPERATION")
    if status == "waiting":
        actions.append("FINISH_WAIT_THEN_NEW_OPERATION")
    elif status == "running":
        actions.append("WAIT_UNTIL_IDLE_THEN_NEW_OPERATION")
    elif status != "idle":
        actions.append("INSPECT_WORKER_STATUS")
    return dict(
        worker_dirty=worker_dirty,
        target_dirty=target_dirty,
        target_unrelated_dirty_count=target_unrelated_dirty_count,
        worker_head=worker_head,
        target_head=target_head,
        worker_status=status,
        recovery_codes=actions,
    )


def branch_wip_status(worktree_path: str, base_ref: str = "") -> dict:
    """Report uncommitted files, unmerged commits, and diff stats relative to base_ref.
    Returns {"error": ...} if git status or the base_ref comparison fails — never a false 'clean'."""
    wt = Path(worktree_path).absolute()
    try:
        base_ref = resolve_base_branch(worktree_path, base_ref)
    except (OSError, RuntimeError, ValueError) as error:
        return {"error": str(error)}
    dirty = _worktree_status(str(wt))
    if dirty.returncode != 0:
        return {"error": f"git status failed: {dirty.stderr.strip()}"}
    uncommitted = [line[3:] for line in dirty.stdout.splitlines() if line]
    log = _git_cmd(
        ["git", "log", f"{base_ref}..HEAD", "--format=%s"],
        cwd=str(wt), capture_output=True, text=True,
    )
    if log.returncode != 0:
        return {"error": f"base_ref '{base_ref}' not found or comparison failed: {log.stderr.strip()}"}
    unmerged = [l for l in log.stdout.strip().splitlines() if l.strip()]

    changed: dict[str, dict] = {}
    for diff_range in (f"{base_ref}...HEAD", "HEAD"):
        stat = _git_cmd(
            ["git", "diff", "--numstat", diff_range],
            cwd=str(wt), capture_output=True, text=True,
        )
        if stat.returncode != 0:
            return {"error": f"git diff failed for '{diff_range}': {stat.stderr.strip()}"}
        for line in stat.stdout.splitlines():
            fields = line.split("\t", 2)
            if len(fields) != 3:
                continue
            added, deleted, path = fields
            entry = changed.setdefault(
                path, {"path": path, "insertions": 0, "deletions": 0, "binary": False},
            )
            if added == "-" or deleted == "-":
                entry["binary"] = True
                continue
            entry["insertions"] += int(added)
            entry["deletions"] += int(deleted)

    for path in uncommitted:
        changed.setdefault(
            path, {"path": path, "insertions": None, "deletions": None, "binary": False},
        )
    changed_files = list(changed.values())
    insertions = sum(f["insertions"] or 0 for f in changed_files)
    deletions = sum(f["deletions"] or 0 for f in changed_files)
    return {
        "base_ref": base_ref,
        "uncommitted": uncommitted,
        "unmerged_commits": unmerged,
        "changed_files": changed_files,
        "insertions": insertions,
        "deletions": deletions,
    }
