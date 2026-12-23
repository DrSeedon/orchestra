"""Broker side of hub-backed workers (V-1008): on-demand upload, safe sync-back, cleanup.

A hub worker never gets credentials. The platform packs only what the task needs from the
worker's VPS worktree, copies it to a private directory on the hub over SSH, lets the hub
thread edit it there, then imports the result back into the worktree through a validator
(`apply_changes`) and commits it. Ordinary archival retains history and provenance;
remote copies are deleted after durable archival; explicit release also removes local metadata.

The hub side is untrusted input: whatever comes back is checked for path escape, links,
size and credential shapes before a single byte reaches the worktree.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field, fields as dataclass_fields
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

from app.hub_turn_usage import validated_context
from app.hub_outbox import MAX_OUTBOX_BYTES, OUTBOX_NAME
from app import publication_secrets
from app import worktree_dirs
from app.worktree_dirs import install_regular, open_regular, workspace_directory, workspace_subdirectory

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
STATE_DIR = DATA_DIR / "hub-workspaces"

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 300 * 1024 * 1024
MAX_FILES = 20_000
MEDIA_ARTIFACT_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".wav", ".mp3", ".ogg", ".zip", ".whl"})


def benign_artifact_rejection(path: str, reason: str) -> bool:
    # Reasons originate only from the validator, never from provider prose.
    return reason == "exceeds per-file size limit" or (
        reason == "gitignored media artifact" and Path(path).suffix.lower() in MEDIA_ARTIFACT_SUFFIXES
    )


# Broker transport only: retained for pending/uncertain sends until workspace release,
# never uploaded as source or imported/committed as a worker result.
PROMPT_DIR = ".orchestra-hub-inputs"

# Copied from the VPS, never resolved through PATH (the hub's uv is a PC relay).
HUB_UV_VERSION = "0.11.28"
HUB_UV_BIN = f".local/share/orchestra/tools/uv/{HUB_UV_VERSION}/bin"
HUB_UV_INSTRUCTIONS = (
    "For a Python copy with pyproject.toml and uv.lock, the broker provisions real uv "
    f"{HUB_UV_VERSION}. In each test shell run:\n"
    f'export PATH="$HOME/{HUB_UV_BIN}:$PATH"\n'
    "uv run --frozen python -m pytest <paths> -q\n"
    "The system uv is a dispatcher to a connected PC; use the provisioned binary. "
    "uv may fetch the locked dependencies from PyPI and write its own cache under HOME; "
    "tests themselves must stay offline. Keep the environment at the default .venv. "
    "If setup or imports fail, report the exact blocker and unrun checks; never replace "
    "the lock or claim another runner is the required check.\n\n"
)

_WS_ID = re.compile(r"^hub-[0-9a-f]{16}$")
_BASE_ID = re.compile(r"^proj-[0-9a-f]{12}$")
_THREAD_ID = re.compile(r"^[A-Za-z0-9:_-]{1,80}$")
_SCRUB_SCRIPT = r"""
ws="$1"; tid="$2"; logdir="$3"
[ -n "$ws" ] || exit 0
for d in "$HOME/.claude/projects" "$HOME/.cache/claude-cli-nodejs"; do
  [ -d "$d" ] && find "$d" -maxdepth 1 -mindepth 1 -type d -name "*$ws*" -exec rm -rf -- {} +
done
for d in "$HOME/.claude/sessions" "$HOME/.codex/sessions" "$HOME/.grok/sessions"; do
  [ -d "$d" ] && grep -rlF -- "$ws" "$d" 2>/dev/null | xargs -r rm -f --
done
if [ "$tid" != "-" ] && [ -n "$tid" ]; then
  stid="$(printf %s "$tid" | tr ':' '-')"
  if [ -n "$stid" ]; then
    default_logdir="$HOME/.t3/userdata/logs/provider"
    for pdir in "$logdir" "$default_logdir"; do
      if [ "$pdir" != "-" ] && [ -n "$pdir" ] && [ -d "$pdir" ]; then
        find "$pdir" -maxdepth 1 -type f \( -name "events.$stid.log*" -o -name "*$stid*" \) -delete
      fi
    done
  fi
fi
exit 0
"""
_SAFE_REMOTE = re.compile(r"^/[A-Za-z0-9_./-]+$")

# Directory names that never travel in either direction.
BLOCKED_DIRS = frozenset({
    PROMPT_DIR,
    ".git", ".ssh", ".gnupg", ".aws", ".docker", ".kube", ".claude", ".codex", ".grok",
    ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})
BLOCKED_NAMES = frozenset({
    ".mcp.json", ".npmrc", ".pypirc", ".netrc", ".pgpass", ".git-credentials",
    "credentials", "credentials.json", "secrets.json", "token", "id_rsa", "id_ed25519",
    "id_ecdsa", "id_dsa",
})
BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".token", ".keystore", ".jks", ".gpg")
_ENV_OK_SUFFIXES = (".example", ".sample", ".template", ".dist")

_SECRET_SHAPES = tuple(pattern for _, pattern in publication_secrets.HUB_SECRET_SHAPES)


def base_id_for(scope: str) -> str:
    return "proj-" + hashlib.sha256(os.path.realpath(scope).encode()).hexdigest()[:12]


def _install_tag() -> str:
    """Several Orchestra installations may share one hub account; each sweeps only its own root."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", socket.gethostname())[:40] or "host"


@dataclass(frozen=True)
class ProjectOptions:
    """Per-project hub settings (data/hub-projects.json, keyed by the project's scope path)."""

    max_total_bytes: int = MAX_TOTAL_BYTES
    max_files: int = MAX_FILES
    max_file_bytes: int = MAX_FILE_BYTES
    persistent: bool = False   # keep a warm copy of the project on the hub between workers
    clean_start: bool = False  # owner request: a worker may begin a NEW copy beside quarantined private-file records


def project_entry(scope: str, *, use_defaults: bool = False) -> dict:
    """Read an exact project match. Wildcard defaults are for transfer settings only."""
    path = Path(os.environ.get("ORCHESTRA_HUB_PROJECTS_FILE", "").strip() or DATA_DIR / "hub-projects.json")
    try:
        table = json.loads(path.read_text())
        real_scope = os.path.realpath(scope or "")
        entry = next((v for k, v in table.items()
                      if k and k != "*" and os.path.realpath(k) == real_scope), None)
        if use_defaults and not isinstance(entry, dict):
            entry = table.get("*")
    except (OSError, ValueError, AttributeError, RecursionError):
        return {}
    return entry if isinstance(entry, dict) else {}


def project_options(scope: str) -> ProjectOptions:
    """Settings for the project at `scope`; the file is read per turn, so edits need no restart."""
    entry = project_entry(scope, use_defaults=True)
    if not entry:
        return ProjectOptions()
    mb = 1024 * 1024

    def number(key: str, default: int, unit: int = 1) -> int:
        value = entry.get(key)
        return int(value * unit) if isinstance(value, (int, float)) and value > 0 else default

    return ProjectOptions(
        max_total_bytes=number("max_total_mb", MAX_TOTAL_BYTES, mb),
        max_files=number("max_files", MAX_FILES),
        max_file_bytes=number("max_file_mb", MAX_FILE_BYTES, mb),
        persistent=entry.get("persistent") is True,
        clean_start=entry.get("clean_start") is True,
    )


def require_scope(paths: list[str] | None, options: ProjectOptions) -> None:
    """Copy only what the worker needs: only a persistent project may go to the hub without
    an owned_dirs list. Refused before anything is uploaded."""
    if paths or options.persistent:
        return
    raise HubWorkspaceError(
        "this hub worker has no owned_dirs, and only projects marked persistent in data/hub-projects.json "
        "go to the hub whole. Nothing was uploaded. The orchestrator must set owned_dirs: call "
        "set_worker_owned_dirs for this worker with the directories (or files) the task touches; "
        "repo-level files such as CLAUDE.md and pyproject.toml always go along.")


class HubWorkspaceError(RuntimeError):
    """Safe-to-display failure of the broker."""


class HubFilePolicyError(HubWorkspaceError):
    """The remote workspace path is structurally unsafe; preserve it for inspection."""


def assert_file_policy(*path_sets) -> None:
    """Validate workspace-relative paths, independent of company-data filenames.

    Owner decision, 2026-11-04: company records and KB are authorized Hub input,
    including records retained under the superseded filename policy.
    """
    for paths in path_sets:
        for rel in paths:
            _clean_rel(rel)


# ── credential exclusion ─────────────────────────────────────────────────────────────


def blocked_reason(rel: str) -> str | None:
    """Why a worktree-relative path must not cross the boundary, by name alone."""
    if Path(rel).name == OUTBOX_NAME:
        return "broker outbox file"
    parts = rel.split("/")
    for part in parts[:-1]:
        if part in BLOCKED_DIRS:
            return f"directory {part}"
    name = parts[-1]
    lower = name.lower()
    if name in BLOCKED_DIRS:
        return f"directory {name}"
    if lower in BLOCKED_NAMES:
        return f"credential file name {name}"
    if lower.endswith(BLOCKED_SUFFIXES):
        return f"credential file suffix {name}"
    if lower == ".env" or (lower.startswith(".env.") and not lower.endswith(_ENV_OK_SUFFIXES)):
        return f"env file {name}"
    return None


def known_secret_values(extra: list[str] | None = None) -> list[str]:
    """Literal values of our own credentials: secret-looking environment variables and the
    files under data/secrets. A file or prompt containing one of them must not leave."""
    values = {value for _, value in publication_secrets.literal_rules(
        data_dir=DATA_DIR,
    )}
    values.update(extra or [])
    return sorted((v for v in values if len(v) >= publication_secrets._MIN_LEN), key=len, reverse=True)


def secret_in_text(text: str, known: list[str]) -> str | None:
    for value in known:
        if value in text:
            return "a literal platform credential"
    for shape in _SECRET_SHAPES:
        if shape.search(text):
            return "a credential-shaped string"
    return None


def redact_secrets(text: str, known: list[str]) -> str:
    """Mask credentials inside quoted history. A model switch must not be blocked for good by an
    old chat line, but the credential itself never goes to the hub."""
    for value in known:
        text = text.replace(value, "[redacted]")
    for shape in _SECRET_SHAPES:
        text = shape.sub("[redacted]", text)
    return text


def assert_no_secret(text: str, known: list[str], what: str) -> None:
    reason = secret_in_text(text, known)
    if reason:
        raise HubWorkspaceError(f"{what} contains {reason}; refusing to send it to the hub")


# ── upload plan ──────────────────────────────────────────────────────────────────────


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _uv_snapshot(scratch: Path) -> tuple[Path, str, str]:
    """Freeze the trusted VPS binary so hashing, validation and upload use the same bytes."""
    source = Path.home() / ".local/bin/uv"
    snapshot = scratch / "uv-upload"
    try:
        shutil.copyfile(source, snapshot)
        with snapshot.open("rb") as handle:
            header = handle.read(20)
        if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\x3e\x00":
            raise HubWorkspaceError("hub uv source ~/.local/bin/uv must be a Linux x86_64 ELF binary")
        snapshot.chmod(0o700)
        result = subprocess.run([str(snapshot), "--version"], capture_output=True, text=True,
                                check=True, timeout=20)
        version = result.stdout.strip()
        if version.split()[:2] != ["uv", HUB_UV_VERSION] or "\n" in version:
            raise HubWorkspaceError(f"hub uv source must be version {HUB_UV_VERSION}")
        return snapshot, sha256_file(snapshot), version
    except (OSError, subprocess.SubprocessError) as exc:
        raise HubWorkspaceError(
            f"cannot prepare hub uv {HUB_UV_VERSION} from ~/.local/bin/uv ({type(exc).__name__})"
        ) from None


_INSTRUCTION_PEER = {"AGENTS.md": "CLAUDE.md", "CLAUDE.md": "AGENTS.md"}


@dataclass(frozen=True)
class _InstructionAlias:
    name: str
    source: str
    link_id: tuple[int, int, int]
    source_id: tuple[int, int, int]


def _file_id(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _instruction_alias(root: Path, candidates: Collection[str] | None) -> _InstructionAlias | None:
    """Only direct root siblings independently included in the copy. Never resolve a link."""
    if not candidates or not all(name in candidates for name in _INSTRUCTION_PEER):
        return None
    for name, source in _INSTRUCTION_PEER.items():
        try:
            link = (root / name).lstat()
            if not stat.S_ISLNK(link.st_mode) or os.readlink(root / name) not in (source, "./" + source):
                continue
            target = (root / source).lstat()
            if stat.S_ISREG(target.st_mode):
                return _InstructionAlias(name, source, _file_id(link), _file_id(target))
        except OSError:
            continue
    return None


@dataclass
class UploadPlan:
    manifest: dict[str, str] = field(default_factory=dict)   # rel path -> sha256
    skipped: list[tuple[str, str]] = field(default_factory=list)
    total_bytes: int = 0
    new_paths: list[str] = field(default_factory=list)       # owned paths that are not in HEAD at all
    materialized: list[str] = field(default_factory=list)    # owned paths pulled in from the sparse cone
    alias: _InstructionAlias | None = None
    sizes: dict[str, int] = field(default_factory=dict)


def _git_files(root: Path, *paths: str) -> list[str] | None:
    done = _git_out(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths)
    if done is None or done.returncode:
        # Enumeration can fall back to the local tree. Input provenance and
        # staging still require a usable Git index in the exact checkout.
        return None
    return sorted({p for p in done.stdout.decode("utf-8", "surrogateescape").split("\0") if p})


def _git_out(root: Path, *args: str) -> subprocess.CompletedProcess | None:
    from app.workspace import WorktreeRemovalError, bounded_git_env

    try:
        with workspace_directory(root):
            env = bounded_git_env(root)
        return subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True, timeout=120)
    except WorktreeRemovalError as error:
        return subprocess.CompletedProcess(args, 128, b"", str(error).encode())
    except (OSError, subprocess.SubprocessError):
        return None


def _head_files(root: Path, rel: str) -> list[str]:
    """Files committed in HEAD under `rel` (a file or a directory); [] when none or no HEAD yet."""
    done = _git_out(root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", rel)
    if done is None or done.returncode != 0:
        return []
    return [p for p in done.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def _sparse_state(root: Path) -> tuple[bool, bool]:
    """(sparse checkout enabled, cone mode)."""
    def flag(key: str) -> bool:
        done = _git_out(root, "config", "--get", key)
        return bool(done and done.returncode == 0 and done.stdout.strip().lower() == b"true")
    return flag("core.sparseCheckout"), flag("core.sparseCheckoutCone")


def prepare_scope(root: Path, prefixes: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Make every owned path usable before the upload is planned.

    Returns (in_head, new, materialized):
    * a path with files in HEAD that a sparse checkout left off disk is added to the cone, so the
      hub gets the worker's real work area instead of an empty copy (V-1008);
    * a path that is not in HEAD at all is allowed (the worker may create it) and reported as new.
    A non-git directory has no HEAD, so nothing is known and nothing is changed."""
    if _git_out(root, "rev-parse", "--git-dir") is None:
        return [], [], []
    sparse, cone = _sparse_state(root)
    in_head: list[str] = []
    new: list[str] = []
    materialized: list[str] = []
    for rel in prefixes:
        files = _head_files(root, rel)
        if not files:
            if not (root / rel).exists():
                new.append(rel)
            continue
        in_head.append(rel)
        if not sparse or all(os.path.lexists(root / f) for f in files):
            continue
        # In cone mode only directories can be added: a file asks for its parent directory.
        target = rel.rstrip("/")
        if cone and files == [target]:
            target = target.rpartition("/")[0]
        if target:
            done = _git_out(root, "sparse-checkout", "add", "--", target)
            if done is None or done.returncode != 0:
                detail = done.stderr.decode("utf-8", "replace").strip() if done else "git unavailable"
                raise HubWorkspaceError(
                    f"owned path {rel!r} is committed but outside this worktree's sparse checkout, and "
                    f"`git sparse-checkout add {target}` failed: {detail}. Nothing was uploaded.")
        materialized.append(rel)
    return in_head, new, materialized


def _walk_files(root: Path) -> list[str]:
    found: list[str] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in BLOCKED_DIRS]
        for name in files:
            found.append(os.path.relpath(os.path.join(current, name), root))
    return sorted(found)


def _owned_by(rel: str, prefixes: list[str]) -> bool:
    return any(rel == p.rstrip("/") or rel.startswith(p.rstrip("/") + "/") for p in prefixes)


def _under(rel: str, prefixes: list[str] | None) -> bool:
    if not prefixes:
        return True
    if "/" not in rel:      # repo-level files (CLAUDE.md, pyproject...) always come with a subset
        return True
    return any(rel == p or rel.startswith(p.rstrip("/") + "/") for p in prefixes)


def plan_upload(root: Path, paths: list[str] | None = None,
                known: list[str] | None = None,
                options: ProjectOptions | None = None) -> UploadPlan:
    """Pick the files that may go to the hub: tracked + untracked-not-ignored, restricted to
    `paths` (the worker's owned_dirs) when set, minus everything credential-like.

    Only what is checked out is considered: a sparse worktree lists skip-worktree entries in
    the index but they are absent on disk, so the cone is honoured. Paths that are not uploaded
    are not in the manifest, so a later sync never treats them as deleted."""
    root = root.absolute()
    with workspace_directory(root) as directory:
        return _plan_upload(root, directory, paths, known, options)


def _plan_upload(root, directory, paths, known, options) -> UploadPlan:
    options = options or ProjectOptions()
    prefixes = [_clean_rel(p) for p in paths] if paths else None
    known = known_secret_values() if known is None else known
    plan = UploadPlan()
    in_head: list[str] = []
    if prefixes:
        in_head, plan.new_paths, plan.materialized = prepare_scope(root, prefixes)
    candidates = _git_files(root)
    alias = _instruction_alias(root, candidates)
    if candidates is None:
        candidates = _walk_files(root)
    elif alias:
        # Charge a second regular file only after its source passed every normal check.
        candidates.remove(alias.name)
        candidates.append(alias.name)
    over: dict[str, int] = {}          # bytes per top-level entry, filled once a limit is hit
    limit_hit = False
    for rel in candidates:
        if not _under(rel, prefixes):
            continue
        is_alias = alias is not None and rel == alias.name
        if is_alias and alias.source not in plan.manifest:
            plan.skipped.append((rel, "symlink"))
            continue
        full = Path(alias.source if is_alias else rel)
        try:
            with workspace_subdirectory(directory, full.parent) as parent:
                info = os.stat(full.name, dir_fd=parent, follow_symlinks=False)
        except OSError:
            continue          # tracked but absent (sparse checkout, deleted)
        if not stat.S_ISREG(info.st_mode):
            if stat.S_ISLNK(info.st_mode):
                plan.skipped.append((rel, "symlink"))
            continue
        reason = blocked_reason(rel)
        if reason:
            plan.skipped.append((rel, reason))
            continue
        if info.st_size > options.max_file_bytes:
            plan.skipped.append((rel, "larger than the per-file limit"))
            continue
        if not limit_hit and (plan.total_bytes + info.st_size > options.max_total_bytes
                              or len(plan.manifest) >= options.max_files):
            limit_hit = True
            for done in plan.manifest:
                top = done.split("/", 1)[0] if "/" in done else "(top-level files)"
                over[top] = over.get(top, 0) + plan.sizes[done]
        if limit_hit:
            top = rel.split("/", 1)[0] if "/" in rel else "(top-level files)"
            over[top] = over.get(top, 0) + info.st_size
            continue
        if is_alias:
            if _file_id(info) != alias.source_id or info.st_size != plan.sizes[alias.source]:
                raise HubWorkspaceError(f"{rel}: instruction source changed during planning")
            plan.alias = alias
            plan.manifest[rel] = plan.manifest[alias.source]
        else:
            _, data = _read_upload(directory, rel, info.st_size, alias)
            if _bytes_has_secret(data, known):
                plan.skipped.append((rel, "contains a credential"))
                continue
            plan.manifest[rel] = hashlib.sha256(data).hexdigest()
        plan.sizes[rel] = info.st_size
        plan.total_bytes += info.st_size
    if limit_hit:
        biggest = ", ".join(f"{name} ({size // (1024 * 1024)} MiB)"
                            for name, size in sorted(over.items(), key=lambda kv: -kv[1])[:5])
        scope = "owned_dirs is already set but still too big" if prefixes else "no owned_dirs is set"
        raise HubWorkspaceError(
            f"the checked-out tree is too large for the hub (limit {options.max_total_bytes // (1024 * 1024)} MiB / "
            f"{options.max_files} files; {scope}). Narrow what the worker gets: spawn it with owned_dirs=[...] "
            f"naming only the directories the task touches (or set_worker_owned_dirs), use a sparse "
            f"checkout, or raise this project's limits in the hub projects file (max_total_mb / max_files). "
            f"Largest top-level entries: {biggest}")
    if in_head and not any(_owned_by(rel, in_head) for rel in plan.manifest):
        why = f" ({len(plan.skipped)} files were excluded: credentials, limits or symlinks)" if plan.skipped else ""
        raise HubWorkspaceError(
            f"none of the worker's owned paths that exist in HEAD produced a file to upload: "
            f"{', '.join(in_head)}{why}. Nothing was uploaded: an empty copy would look like missing "
            f"files to the hub worker. Check owned_dirs (set_worker_owned_dirs) and that these paths "
            f"are checked out and not deleted in the worktree.")
    return plan


def _clean_rel(rel: str) -> str:
    rel = rel.strip().replace("\\", "/")
    if not rel or rel.startswith("/") or ".." in rel.split("/") or "\0" in rel:
        raise HubWorkspaceError(f"path {rel!r} is not a path inside the worktree")
    return rel.removeprefix("./")


def _read_upload(directory: int, rel: str, size: int | None,
                 alias: _InstructionAlias | None) -> tuple[os.stat_result, bytes]:
    """Open each component without following links and bound the read to the planned size."""
    path = Path(rel)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise HubWorkspaceError(f"{rel}: invalid upload path")
    try:
        with workspace_subdirectory(directory, path.parent) as parent:
            handle = open_regular(parent, path.name)
        with handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise HubWorkspaceError(f"{rel}: is no longer a regular file; upload stopped")
            if alias and rel == alias.source and _file_id(info) != alias.source_id:
                raise HubWorkspaceError(f"{rel}: instruction source changed before read")
            if size is None:
                size = info.st_size
            data = handle.read(size + 1)
            if info.st_size != size or len(data) != size:
                raise HubWorkspaceError(f"{rel}: size changed during upload")
            return info, data
    except OSError as error:
        raise HubWorkspaceError(
            f"{rel}: cannot be read for upload ({error.strerror or error}); "
            f"it changed after the upload was planned") from error


def _bytes_has_secret(data: bytes, known: list[str]) -> bool:
    if b"\0" in data[:4096]:
        return any(v.encode() in data for v in known)
    return secret_in_text(data.decode("utf-8", "ignore"), known) is not None


def write_tar(root: Path, rels: list[str], out: Path, known: list[str] | None = None,
              *, plan: UploadPlan | None = None) -> None:
    """Pack exactly the bytes that were checked for credentials.

    `plan_upload` scans a file, the upload happens later: a file rewritten in between
    (or swapped for a symlink) used to go out unchecked. Each file is now opened without
    following links, read once, scanned, and that same buffer is what enters the archive.
    """
    assert_file_policy(rels)
    known = known_secret_values() if known is None else known
    alias = plan.alias if plan else None
    if alias and alias != _instruction_alias(root, _git_files(root, *_INSTRUCTION_PEER)):
        raise HubWorkspaceError(f"{alias.name}: instruction alias changed after planning")
    with workspace_directory(root) as directory, tarfile.open(out, "w") as archive:
        for rel in rels:
            source = alias.source if alias and rel == alias.name else rel
            st, data = _read_upload(directory, source, plan.sizes.get(rel) if plan else None, alias)
            if _bytes_has_secret(data, known):
                raise HubWorkspaceError(
                    f"{rel}: contains a credential after the upload was planned; upload stopped")
            if plan and hashlib.sha256(data).hexdigest() != plan.manifest.get(rel):
                raise HubWorkspaceError(f"{rel}: changed after the upload was planned; upload stopped")
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mode = stat.S_IMODE(st.st_mode)
            info.mtime = int(st.st_mtime)
            info.type = tarfile.REGTYPE
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(data))
    if alias and alias != _instruction_alias(root, _git_files(root, *_INSTRUCTION_PEER)):
        raise HubWorkspaceError(f"{alias.name}: instruction alias changed during upload")


# ── transport (SSH) ──────────────────────────────────────────────────────────────────


@cache
def _directory_program() -> str:
    # The remote does not install Orchestra. Ship the same stdlib-only fd helpers
    # in the command, leaving stdin available for the binary transport payload.
    return Path(worktree_dirs.__file__).read_text(encoding="utf-8")


def _directory_command(program: str, *args: str) -> str:
    return shlex.join(("python3", "-I", "-c", _directory_program() + "\nimport sys\n" + program, *args))


_UNPACK_UPLOAD = """
import tarfile
with workspace_directory(Path(sys.argv[1]), create=True, repair=True) as root:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for member in archive:
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts or "\\0" in member.name:
                raise ValueError("invalid Hub upload path")
            if member.isdir():
                with workspace_subdirectory(root, path.parent, create=True, repair=True) as parent:
                    if path.parts:
                        with workspace_subdirectory(parent, Path(path.name), create=True, repair=True,
                                                    mode=member.mode & 0o1777, preserve_mode=True):
                            pass
                continue
            if not member.isreg() or not path.parts:
                raise ValueError("Hub upload requires regular files or directories")
            with workspace_subdirectory(root, path.parent, create=True, repair=True) as parent:
                with archive.extractfile(member) as source:
                    install_regular(parent, path.name, source, member.mode & 0o777,
                                    mtime_ns=int(member.mtime * 1_000_000_000))
"""


_COPY_BASE = """
def copy_tree(source, dest):
    reader = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=source)
    try:
        for name in os.listdir(reader):
            info = os.stat(name, dir_fd=source, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with workspace_subdirectory(source, Path(name), repair=True) as subsource:
                    with workspace_subdirectory(dest, Path(name), create=True, repair=True,
                                                mode=stat.S_IMODE(info.st_mode), preserve_mode=True) as subdest:
                        copy_tree(subsource, subdest)
            else:
                with open_regular(source, name) as handle:
                    info = os.fstat(handle.fileno())
                    install_regular(dest, name, handle, info.st_mode & 0o777,
                                    mtime_ns=info.st_mtime_ns)
    finally:
        os.close(reader)

with workspace_directory(Path(sys.argv[1]), repair=True) as source:
    with workspace_directory(Path(sys.argv[2]), create=True, repair=True) as dest:
        if os.path.samestat(os.fstat(source), os.fstat(dest)):
            raise ValueError("Hub base and destination are the same directory")
        copy_tree(source, dest)
"""


@dataclass(frozen=True)
class HubSsh:
    target: str                  # user@host or "local" for local t3-vps mode
    key: str
    workspace_root: str          # absolute dir, e.g. /home/user/orchestra-ws or $HOME/.local/share/t3-vps/workspaces

    @property
    def is_local(self) -> bool:
        return self.target.strip().lower() == "local"

    @classmethod
    def from_env(cls) -> "HubSsh | None":
        local_flag = os.environ.get("ORCHESTRA_HUB_LOCAL", "").strip().lower() in {"1", "true", "yes", "on"}
        target = os.environ.get("ORCHESTRA_HUB_SSH", "").strip()
        key = os.environ.get("ORCHESTRA_HUB_SSH_KEY", "").strip()
        if local_flag or target.lower() == "local":
            ws_root = (
                os.environ.get("ORCHESTRA_HUB_WORKSPACE_ROOT", "").strip()
                or os.environ.get("ORCHESTRA_HUB_BASE_DIR", "").strip()
            )
            return cls("local", "", ws_root)
        if not target or not key:
            return None
        return cls(target, key, os.environ.get("ORCHESTRA_HUB_WORKSPACE_ROOT", "").strip())

    def _argv(self, remote: str) -> list[str]:
        if self.is_local:
            return ["/bin/sh", "-c", remote]
        sock = f"/tmp/orchestra-hub-{os.getuid()}-%C"
        return [
            "ssh", "-i", self.key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=20",
            "-o", "ControlMaster=auto", "-o", f"ControlPath={sock}", "-o", "ControlPersist=120",
            self.target, remote,
        ]

    async def run(self, remote: str, *, stdin: Path | None = None, stdout: Path | None = None,
                  timeout: float = 600, max_out: int | None = MAX_TOTAL_BYTES * 2) -> bytes:
        # Only file-backed output may be unlimited; command replies still use
        # the existing buffered contract. Return archives never live in RAM.
        if max_out is None and stdout is None:
            raise ValueError("unlimited hub output requires a destination file")
        with _Open(stdin, "rb") as fin, _Open(stdout, "wb") as fout:
            proc = await asyncio.create_subprocess_exec(
                *self._argv(remote),
                stdin=fin if fin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async def download() -> bytes:
                received = 0
                while chunk := await proc.stdout.read(
                        65536 if max_out is None else min(65536, max_out - received + 1)):
                    received += len(chunk)
                    if max_out is not None and received > max_out:
                        raise HubWorkspaceError(
                            f"hub workspace download exceeds the size limit: received at least "
                            f"{received} bytes, limit {max_out} bytes (transfer stopped)")
                    fout.write(chunk)
                return b""

            async def drain(pipe, *, keep: int = 0) -> bytes:
                # Drain even discarded diagnostics so SSH cannot block on stderr.
                # Also used after a failed write/cancellation: communicate() would
                # buffer the rest of a potentially unlimited archive in memory.
                saved = bytearray()
                while chunk := await pipe.read(65536):
                    if keep:
                        saved.extend(chunk)
                        del saved[:-keep]  # preserve the final remote error, not just its prefix
                return bytes(saved)

            readers = []
            try:
                if fout:
                    readers = [asyncio.create_task(download()), asyncio.create_task(drain(proc.stderr, keep=65536)),
                               asyncio.create_task(proc.wait())]
                    out, err, _ = await asyncio.wait_for(asyncio.gather(*readers), timeout)
                else:
                    out, err = await asyncio.wait_for(proc.communicate(), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError, HubWorkspaceError, OSError) as exc:
                if proc.returncode is None:
                    proc.kill()
                # A failed reader must not leave a pending pipe task or SSH process.
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
                if fout:
                    await asyncio.gather(drain(proc.stdout), drain(proc.stderr), proc.wait())
                else:
                    await proc.wait()
                if isinstance(exc, asyncio.TimeoutError):
                    raise HubWorkspaceError("hub SSH command timed out") from None
                raise
        if proc.returncode != 0:
            raise HubWorkspaceError(_ssh_failure(remote, proc.returncode, out, err, stdout is not None))
        if stdout is not None and max_out is not None and stdout.stat().st_size > max_out:
            raise HubWorkspaceError(
                f"hub workspace download exceeds the size limit: received {stdout.stat().st_size} "
                f"bytes, limit {max_out} bytes")
        return out or b""

    async def home(self) -> str:
        return (await self.run('printf %s "$HOME"', timeout=60)).decode().strip()

    async def ensure_uv(self, scratch: Path) -> None:
        """Verify on every turn; upload once, or repair corruption, with an atomic rename.

        Only our home-directory tool area is touched. Parallel workers have unique temporary
        files and publish only a complete, checksum- and version-verified executable.
        """
        snapshot = scratch / "uv-upload"
        try:
            payload, digest, version = await asyncio.to_thread(_uv_snapshot, scratch)
            binary = f'"$HOME/{HUB_UV_BIN}/uv"'
            check = (
                f'test -x {binary} && '
                f'test "$(sha256sum {binary} | cut -d " " -f 1)" = {shlex.quote(digest)} && '
                f'test "$({binary} --version)" = {shlex.quote(version)}'
            )
            probe = (
                'test "$(uname -sm)" = "Linux x86_64" || '
                '{ echo "hub uv requires Linux x86_64" >&2; exit 1; }; '
                f'if {check}; then printf ready; else printf install; fi'
            )
            status = await self.run(probe, timeout=60)
            if status == b"ready":
                return
            if status != b"install":
                raise HubWorkspaceError("unexpected hub uv verification response")
            install = (
                f'set -eu; umask 077; mkdir -p -- "$HOME/{HUB_UV_BIN}"; '
                f'tmp=$(mktemp "$HOME/{HUB_UV_BIN}/.uv.XXXXXXXX"); '
                "trap 'rm -f -- \"$tmp\"' EXIT; "
                'cat > "$tmp"; '
                f'test "$(sha256sum "$tmp" | cut -d " " -f 1)" = {shlex.quote(digest)} || '
                '{ echo "hub uv upload checksum mismatch" >&2; exit 1; }; '
                'chmod 700 "$tmp"; '
                f'test "$("$tmp" --version)" = {shlex.quote(version)} || '
                '{ echo "hub uv upload version mismatch" >&2; exit 1; }; '
                f'mv -f -- "$tmp" {binary}'
            )
            await self.run(install, stdin=payload, timeout=180)
        finally:
            snapshot.unlink(missing_ok=True)

    async def root(self) -> str:
        if self.workspace_root:
            root = self.workspace_root
        else:
            root = f"{await self.home()}/orchestra-ws/{_install_tag()}"
        if not _SAFE_REMOTE.match(root) or ".." in root.split("/") or root.count("/") < 3:
            raise HubWorkspaceError("hub workspace root must be an absolute path of our own area")
        return root

    async def dir_for(self, ws_id: str) -> str:
        if not _WS_ID.match(ws_id):
            raise HubWorkspaceError("invalid workspace id")
        return f"{await self.root()}/{ws_id}"

    async def put(self, remote_dir: str, tar_path: Path) -> None:
        """Unpack a tar into the workspace, creating it when this is the first upload (or an
        earlier upload died before the directory existed)."""
        _check_remote(remote_dir)
        await self.run(_directory_command(_UNPACK_UPLOAD, remote_dir), stdin=tar_path)

    async def put_prompt(self, remote_dir: str, data: bytes, scratch: Path) -> str:
        """Publish complete UTF-8 input atomically through the existing workspace transport."""
        _check_remote(remote_dir, base_ok=False)
        if len(data) > MAX_FILE_BYTES:
            raise HubWorkspaceError(f"hub task prompt exceeds the workspace file limit ({MAX_FILE_BYTES} bytes)")
        digest = hashlib.sha256(data).hexdigest()
        rel = f"{PROMPT_DIR}/{digest}.txt"
        source = scratch / "prompt.txt"
        source.write_bytes(data)
        source.chmod(0o600)
        await self.run(_directory_command("""
with workspace_directory(Path(sys.argv[1]), repair=True) as root:
    with workspace_subdirectory(root, Path(sys.argv[2]), create=True, mode=0o700, repair=True) as parent:
        install_regular(parent, sys.argv[3] + ".txt", sys.stdin.buffer, 0o600,
                        digest=sys.argv[3], replace_symlink=True)
""", remote_dir, PROMPT_DIR, digest), stdin=source)
        return rel

    async def delete_files(self, remote_dir: str, rels: list[str]) -> None:
        _check_remote(remote_dir)
        if not rels:
            return
        assert_file_policy(rels)
        fd, path = tempfile.mkstemp(prefix="hub-del-")
        listing = Path(path)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(b"".join(os.fsencode(r) + b"\0" for r in rels))
            await self.run(_directory_command("""
with workspace_directory(Path(sys.argv[1]), repair=True) as root:
    for raw in sys.stdin.buffer.read().split(b"\\0"):
        if not raw:
            continue
        path = Path(os.fsdecode(raw))
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("invalid Hub deletion path")
        try:
            with workspace_subdirectory(root, path.parent, repair=True) as parent:
                os.unlink(path.name, dir_fd=parent)
        except FileNotFoundError:
            pass
""", remote_dir), stdin=listing)
        finally:
            listing.unlink(missing_ok=True)

    async def get(self, remote_dir: str, out: Path, *,
                  max_out: int | None = MAX_TOTAL_BYTES * 2) -> None:
        _check_remote(remote_dir)
        # GNU tar's unanchored exclusions match these exact path components at
        # every depth. Do not consult .gitignore or exclude arbitrary output names.
        # Keep pyvenv.cfg as evidence: apply_changes uses it to preserve legacy
        # manifest entries under custom-named environments instead of deleting them.
        excludes = " ".join(f"--exclude={shlex.quote(name)}" for name in sorted(BLOCKED_DIRS))
        try:
            await self.run(
                f"tar -cf - -C {shlex.quote(remote_dir)} --no-anchored {excludes} "
                "--exclude-tag=pyvenv.cfg .", stdout=out, max_out=max_out)
        except HubWorkspaceError as exc:
            raise HubWorkspaceError(
                f"{exc}; retained workspace {os.path.basename(remote_dir)} for sync-back retry") from exc

    async def list_workspaces(self) -> list[tuple[str, float]]:
        """(workspace id, mtime epoch) of every broker directory under our root."""
        root = await self.root()
        out = await self.run(
            f"test -d {shlex.quote(root)} && find {shlex.quote(root)} -maxdepth 1 -mindepth 1 "
            f"-type d -name 'hub-*' -printf '%f %T@\\n'; true", timeout=120)
        found = []
        for line in out.decode().splitlines():
            name, _, mtime = line.partition(" ")
            if _WS_ID.match(name):
                found.append((name, float(mtime or 0)))
        return found

    async def scrub_traces(self, ws_id: str, thread_id: str) -> None:
        """Delete what the hub's providers wrote about this workspace outside the T3 store:
        Claude/Codex/Grok session transcripts and the per-thread provider log. Every match is
        keyed by the unique workspace id (or our thread id), so nothing else can be hit. The
        per-thread provider log directory is deployment-specific: ORCHESTRA_HUB_PROVIDER_LOG_DIR."""
        if not _WS_ID.match(ws_id) or (thread_id and not _THREAD_ID.match(thread_id)):
            raise HubWorkspaceError("invalid workspace or thread id")
        if self.is_local:
            # The remote cleanup script searches provider homes under HOME. In local
            # transport those belong to Orchestra, not the disposable hub workspace.
            return
        script = Path(tempfile.mkstemp(prefix="hub-scrub-")[1])
        try:
            script.write_text(_SCRUB_SCRIPT)
            logdir = os.environ.get("ORCHESTRA_HUB_PROVIDER_LOG_DIR", "").strip() or "-"
            if logdir != "-" and not _SAFE_REMOTE.match(logdir):
                raise HubWorkspaceError("ORCHESTRA_HUB_PROVIDER_LOG_DIR must be an absolute path")
            await self.run(f"bash -s -- {shlex.quote(ws_id)} {shlex.quote(thread_id or '-')} "
                           f"{shlex.quote(logdir)}", stdin=script, timeout=300)
        finally:
            script.unlink(missing_ok=True)

    async def base_dir_for(self, scope: str) -> str:
        return f"{await self.root()}/{base_id_for(scope)}"

    async def copy_dir(self, source: str, dest: str) -> None:
        """Copy a persistent base into a fresh worker workspace, entirely on the hub."""
        _check_remote(source)
        _check_remote(dest, base_ok=False)
        await self.run(_directory_command(_COPY_BASE, source, dest), timeout=1800)

    async def assert_file_policy(self, remote_dir: str) -> None:
        """Validate this exact broker directory without classifying project contents.

        Only lstat's ENOENT means missing; shell test -e also returns false on
        EACCES. No pipeline hides inspection or transport failures. Missing
        directories are allowed for first upload and lost-workspace recovery.
        """
        _check_remote(remote_dir)
        q = shlex.quote(remote_dir)
        probe = (
            "import os, stat, sys\n"
            "try:\n"
            "    info = os.lstat(sys.argv[1])\n"
            "except FileNotFoundError:\n"
            "    sys.exit(3)\n"
            "except OSError as error:\n"
            "    print(f'hub file-policy path inspection failed (errno {error.errno})', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "if not stat.S_ISDIR(info.st_mode):\n"
            "    sys.exit(4)\n"
        )
        found = await self.run(
            f"if test -L {q}; then printf x; else "
            f"python3 -c {shlex.quote(probe)} {q}; policy_rc=$?; "
            'case "$policy_rc" in 0|3) :;; 4) printf x;; *) exit "$policy_rc";; esac; fi')
        if found:
            raise HubFilePolicyError("hub workspace path is not a directory; nothing was uploaded")

    async def assert_fresh_target(self, remote_dir: str) -> None:
        """A clean-start directory must not exist in any form (file, symlink, directory).

        Only lstat's ENOENT means absent; EACCES, ENOTDIR and transport failures propagate."""
        _check_remote(remote_dir, base_ok=False)
        q = shlex.quote(remote_dir)
        probe = (
            "import os, sys\n"
            "try:\n"
            "    os.lstat(sys.argv[1])\n"
            "except FileNotFoundError:\n"
            "    sys.exit(3)\n"
            "except OSError as error:\n"
            "    print(f'hub clean-start path inspection failed (errno {error.errno})', file=sys.stderr)\n"
            "    sys.exit(1)\n"
        )
        found = await self.run(
            f"if test -L {q}; then printf x; else "
            f"python3 -c {shlex.quote(probe)} {q}; fresh_rc=$?; "
            f'case "$fresh_rc" in 0) printf x;; 3) :;; *) exit "$fresh_rc";; esac; fi')
        if found:
            raise HubWorkspaceError("hub clean start: the new workspace directory already exists; nothing was uploaded")

    async def remove(self, remote_dir: str) -> None:
        _check_remote(remote_dir, base_ok=False)
        root = await self.root()
        if not root or root == "/" or not is_safe_hub_workspace_dir(remote_dir, expected_root=root):
            raise HubWorkspaceError("refusing to remove a path outside the workspace root")
        q_target = shlex.quote(remote_dir)
        q_root = shlex.quote(root.rstrip("/"))
        await self.run(
            f'case {q_target} in {q_root}/hub-*) rm -rf -- {q_target} ;; *) exit 1 ;; esac',
            timeout=300,
        )


async def read_hub_turn_usage(ssh: HubSsh, thread_id: str, run_ids: list[str]) -> dict | None:
    """Best-effort numeric telemetry, with one budget for the entire Hub turn."""
    try:
        async with asyncio.timeout(2.9):
            reader = Path(__file__).with_name("hub_turn_usage.py").read_text(encoding="utf-8")
            command = shlex.join(["python3", "-c", reader, thread_id, *run_ids])
            payload = json.loads(await ssh.run(command, timeout=2.5))
            fields = ("input_tokens", "output_tokens", "cache_read_tokens",
                      "cache_create_tokens", "reasoning_tokens")
            if not isinstance(payload, dict) or payload.get("accuracy") != "reported":
                return None
            if any(type(payload.get(key)) is not int or not 0 <= payload[key] < 2**63
                   for key in fields):
                return None
            if payload["cache_read_tokens"] + payload["cache_create_tokens"] > payload["input_tokens"]:
                return None
            context = validated_context(payload.get("context_used_tokens"), payload.get("context_max_tokens"))
            return {**{key: payload[key] for key in fields}, **context, "accuracy": "reported", "cost_usd": 0.0}
    except Exception as exc:
        logger.debug("Hub turn usage unavailable (%s)", type(exc).__name__)
        return None


def _ssh_failure(remote: str, rc: int, out: bytes | None, err: bytes | None, streamed: bool) -> str:
    """An SSH failure message that always says what was run and what came back."""
    said = (err or b"").decode("utf-8", "replace").strip()
    if not said and not streamed:
        said = (out or b"").decode("utf-8", "replace").strip()
    said = said[-300:] or "no output (the remote command failed silently)"
    words = remote.split()
    kind = " ".join(words[:2]) if words else "?"
    return f"hub SSH command failed rc={rc}: {said} [remote command: {kind[:60]}]"


def is_ephemeral_hub_dir(remote_dir: str) -> bool:
    """Return True iff remote_dir points strictly to .../orchestra-ws/<host>/hub-<16hex>."""
    if not remote_dir or not _SAFE_REMOTE.match(remote_dir) or ".." in remote_dir.split("/"):
        return False
    norm = posixpath.normpath(remote_dir)
    if not norm.startswith("/"):
        return False
    parts = [part for part in norm.split("/") if part]
    return (
        len(parts) >= 4
        and parts[-3] == "orchestra-ws"
        and bool(parts[-2])
        and bool(_WS_ID.fullmatch(parts[-1]))
    )


def is_safe_hub_workspace_dir(remote_dir: str, expected_root: str | None = None) -> bool:
    """Strict path guard preventing traversal or accidental deletion outside hub-* workspaces."""
    if not remote_dir or not _SAFE_REMOTE.match(remote_dir) or ".." in remote_dir.split("/"):
        return False
    norm = posixpath.normpath(remote_dir)
    if not norm.startswith("/"):
        return False
    parent = posixpath.dirname(norm)
    name = posixpath.basename(norm)
    if not parent or parent == "/" or not _WS_ID.fullmatch(name):
        return False
    if expected_root is not None:
        exp_norm = posixpath.normpath(expected_root)
        if not exp_norm or exp_norm == "/" or ".." in exp_norm.split("/"):
            return False
        return parent == exp_norm
    return is_ephemeral_hub_dir(norm)


def is_ephemeral_hub_project(project_meta: dict | None, *, expected_remote_dir: str = "") -> bool:
    """True only for ephemeral Hub worker projects named hub-* under orchestra-ws/.../hub-*."""
    if not isinstance(project_meta, dict):
        return False
    title = str(project_meta.get("title") or "").strip()
    ws_root = str(project_meta.get("workspaceRoot") or "").strip().rstrip("/")
    if not ws_root:
        return False
    ws_norm = posixpath.normpath(ws_root)
    title_ok = title.startswith("hub-") or bool(_WS_ID.fullmatch(title.removeprefix("orchestra ").strip()))
    if not title_ok or not is_ephemeral_hub_dir(ws_norm):
        return False
    if expected_remote_dir and is_ephemeral_hub_dir(expected_remote_dir):
        return ws_norm == posixpath.normpath(expected_remote_dir)
    return True


def _check_remote(remote_dir: str, *, base_ok: bool = True) -> None:
    if not _SAFE_REMOTE.match(remote_dir) or ".." in remote_dir.split("/"):
        raise HubWorkspaceError("unsafe remote path")
    name = os.path.basename(remote_dir)
    if not (_WS_ID.match(name) or (base_ok and _BASE_ID.match(name))):
        raise HubWorkspaceError("remote path is not a broker workspace")


class _Open:
    """`open` that tolerates a None path (no redirect)."""

    def __init__(self, path: Path | None, mode: str):
        self._path, self._mode, self._fh = path, mode, None

    def __enter__(self):
        if self._path is not None:
            self._fh = self._path.open(self._mode)
        return self._fh

    def __exit__(self, *_):
        if self._fh:
            self._fh.close()


# ── sync back ────────────────────────────────────────────────────────────────────────


@dataclass
class SyncResult:
    changed: list[str] = field(default_factory=list)      # added or modified
    deleted: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)    # both sides changed: hub copy NOT applied
    rejected: list[tuple[str, str]] = field(default_factory=list)
    manifest: dict[str, str] = field(default_factory=dict)  # updated manifest after the sync
    outbox: bytes = b""     # the worker's outbox file (never imported as a file; the broker executes it)
    mirror: str | None = None  # remote-only regular copy, never a local edit or deletion


def _member_path(name: str) -> str | None:
    rel = name[2:] if name.startswith("./") else name
    if not rel or rel == "." or rel.startswith("/") or "\0" in rel:
        return None
    if ".." in rel.split("/"):
        return None
    return rel


def _snapshot_members(archive: tarfile.TarFile):
    """Walk a disk-backed snapshot without caching every TarInfo (Python 3.12).

    Call next() directly: the normal iterator/getmembers retains all headers.
    Keep only the metadata selected by validation, never the archive's payload.
    """
    while member := archive.next():
        archive.members.clear()
        yield member


def verify_unchanged_snapshot(snapshot: Path, plan: UploadPlan) -> None:
    """Prove that a compact acknowledgement left the uploaded project files unchanged."""
    seen: set[str] = set()
    with tarfile.open(snapshot, "r:") as archive:
        for member in _snapshot_members(archive):
            if member.isdir() and member.name in (".", "./"):
                continue
            rel = _member_path(member.name)
            if rel and (blocked_reason(rel) or "").startswith("directory"):
                continue  # Excluded by HubSsh.get; local fixtures retain these entries.
            if member.isdir() and rel and rel not in plan.manifest and rel != OUTBOX_NAME:
                continue
            if (not member.isreg() or rel not in plan.manifest
                    or rel in seen or member.size != plan.sizes[rel]):
                raise HubWorkspaceError("Hub compact ACK changed the workspace")
            with archive.extractfile(member) as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != plan.manifest[rel]:
                    raise HubWorkspaceError("Hub compact ACK changed the workspace")
            seen.add(rel)
    if seen != plan.manifest.keys():
        raise HubWorkspaceError("Hub compact ACK changed the workspace")


def apply_changes(tar_path: Path, root: Path, manifest: dict[str, str],
                  known: list[str] | None = None,
                  inputs: dict[str, str] | None = None) -> SyncResult:
    """Import a hub workspace snapshot into the worktree, touching only regular files that
    changed relative to `manifest`, never leaving `root`, never importing credentials."""
    root = root.absolute()
    with workspace_directory(root, repair=True) as directory:
        return _apply_changes(tar_path, root, directory, manifest, known, inputs)


def _apply_changes(tar_path, root, directory, manifest, known, inputs) -> SyncResult:
    assert_file_policy(manifest, inputs or {})
    known = known_secret_values() if known is None else known
    inputs = inputs or {}
    input_parents = _parents(inputs)
    result = SyncResult(manifest=dict(manifest))
    alias = _instruction_alias(root, manifest)
    if alias:
        result.mirror = alias.name
    seen: set[str] = set()
    # Name-blocked directories are omitted by the return packager. Their absence
    # is never evidence of an intentional deletion, including in legacy records.
    seen.update(rel for rel in manifest if (blocked_reason(rel) or "").startswith("directory"))
    total = 0
    pending: list[tuple[str, tarfile.TarInfo, str]] = []
    with tarfile.open(tar_path, "r:") as archive:
        # Inspect names first: pyvenv.cfg can follow its siblings in a tar snapshot.
        # Match directory boundaries, independent of the environment's chosen name.
        venvs = {str(Path(rel).parent) for member in _snapshot_members(archive)
                 if (rel := _member_path(member.name)) is not None
                 and Path(rel).name == "pyvenv.cfg"}
    with tarfile.open(tar_path, "r:") as archive:
        def in_virtualenv(rel: str) -> bool:
            path = Path(rel)
            return str(path) in venvs or any(str(parent) in venvs for parent in path.parents)

        for venv in sorted(venvs):
            result.rejected.append((venv, "Python virtualenv (contains pyvenv.cfg)"))
        seen.update(rel for rel in manifest if in_virtualenv(rel))
        for member in _snapshot_members(archive):
            if member.isdir():
                continue
            rel = _member_path(member.name)
            if rel is None:
                result.rejected.append((member.name, "path escapes the workspace"))
                continue
            if in_virtualenv(rel):
                seen.add(rel)  # preserve previously synced files; exclusion is not a deletion
                continue
            if not member.isreg():
                result.rejected.append((rel, "not a regular file (link or special)"))
                continue
            if rel == OUTBOX_NAME:
                handle = archive.extractfile(member)
                result.outbox = handle.read(MAX_OUTBOX_BYTES + 1) if handle else b""
                continue
            reason = blocked_reason(rel)
            if reason:
                if not reason.startswith("directory"):   # caches the hub run left behind are noise
                    result.rejected.append((rel, reason))
                continue
            seen.add(rel)
            if member.size > MAX_FILE_BYTES:
                result.rejected.append((rel, "exceeds per-file size limit"))
                continue
            if total + member.size > MAX_TOTAL_BYTES:
                result.rejected.append((rel, "exceeds the size limit"))
                continue
            handle = archive.extractfile(member)
            data = handle.read() if handle else b""
            digest = hashlib.sha256(data).hexdigest()
            # Upload-origin, untracked files are read-only inputs. Never import or
            # stage a hub rewrite, deletion, or output colliding with one of them.
            if _collides(str(Path(rel)), inputs, input_parents):
                if inputs.get(rel) != digest:
                    result.rejected.append((rel, "collides with a read-only hub input"))
                    # Forget the remote baseline, not the immutable provenance:
                    # the next upload must restore the local original on the hub.
                    result.manifest.pop(str(Path(rel)), None)
                continue
            if manifest.get(rel) == digest:
                continue
            total += member.size
            if b"\0" not in data[:4096] and secret_in_text(data.decode("utf-8", "ignore"), known):
                result.rejected.append((rel, "contains a credential"))
                continue
            if rel == result.mirror:
                # Remember the actual remote bytes for the next guarded refresh.
                # A subsequent independent edit must still trigger a WIP conflict.
                result.manifest[rel] = digest
                result.rejected.append((rel, "read-only instruction alias"))
                continue
            if Path(rel).suffix.lower() in MEDIA_ARTIFACT_SUFFIXES:
                ignored = _git_out(root, "check-ignore", "--quiet", "--", rel)
                if ignored is not None and ignored.returncode == 0:
                    result.rejected.append((rel, "gitignored media artifact"))
                    continue
            pending.append((rel, member, digest))
    # Validate the complete snapshot before applying anything (including deletions).
    # Re-read accepted slices from the broker-owned file instead of retaining up
    # to MAX_TOTAL_BYTES of changed payloads. Credential scanning above still has
    # the independent MAX_FILE_BYTES bound; writes copy in 64 KiB chunks.
    with tarfile.open(tar_path, "r:") as archive:
        for rel, member, new in pending:
            target = Path(rel)
            try:
                with workspace_subdirectory(directory, target.parent, create=True, repair=True) as parent:
                    local, mode = _local_file(parent, target.name)
                    if local is not None and local != new and local != manifest.get(rel):
                        result.conflicts.append(rel)
                        continue
                    if local == new:
                        result.manifest[rel] = new
                        continue
                    mode = 0o644 if mode is None else mode
                    if member.mode & 0o111:
                        # Only principals that already had read access gain
                        # execute access, plus the owner expected by Git.
                        mode |= stat.S_IXUSR | ((mode & 0o444) >> 2)
                    else:
                        mode &= ~0o111
                    with archive.extractfile(member) as source:
                        install_regular(parent, target.name, source, mode, digest=new)
            except OSError as error:
                reason = _import_obstruction(error)
                if reason is None:
                    if error.errno == errno.EIO and error.strerror == "workspace file checksum mismatch":
                        raise HubWorkspaceError("hub return archive changed during import; file not applied") from error
                    raise
                result.rejected.append((rel, reason))
                continue
            result.changed.append(rel)
            result.manifest[rel] = new
    gone = [rel for rel in manifest if rel not in seen]
    missing_count = len(gone)
    for rel in gone:
        if rel in inputs:
            result.rejected.append((rel, "read-only hub input missing from snapshot; preserved"))
            result.manifest.pop(rel, None)  # resend the original on the next upload
    gone = [rel for rel in gone if rel not in inputs]
    if missing_count > 20 and missing_count * 2 > len(manifest):
        result.rejected.append(("*", f"{missing_count} deletions look like a truncated snapshot; ignored"))
        gone = []
    for rel in gone:
        target = Path(rel)
        if rel == result.mirror:
            result.manifest.pop(rel, None)
            result.rejected.append((rel, "read-only instruction alias missing from snapshot"))
            continue
        if _collides(rel, inputs, input_parents):
            result.rejected.append((rel, "collides with a read-only hub input; preserved"))
            continue
        try:
            with workspace_subdirectory(directory, target.parent, repair=True) as parent:
                local, _ = _local_file(parent, target.name)
                if local is not None and local != manifest[rel]:
                    result.conflicts.append(rel)
                    continue
                if local is not None:
                    os.unlink(target.name, dir_fd=parent)
                    result.deleted.append(rel)
        except FileNotFoundError:
            pass
        except OSError as error:
            reason = _import_obstruction(error)
            if reason is None:
                raise
            result.rejected.append((rel, reason))
            continue
        else:
            if local is not None:
                _prune_empty(directory, target.parent)
        result.manifest.pop(rel, None)
    return result


def _local_file(parent: int, name: str) -> tuple[str | None, int | None]:
    try:
        with open_regular(parent, name) as handle:
            info = os.fstat(handle.fileno())
            return hashlib.file_digest(handle, "sha256").hexdigest(), info.st_mode & 0o777
    except FileNotFoundError:
        return None, None


def _import_obstruction(error: OSError) -> str | None:
    if error.errno in {errno.ENOTDIR, errno.ELOOP, errno.EXDEV, errno.EPERM}:
        return "unsafe directory (link, mount or outside worktree ownership)"
    if error.errno == errno.EINVAL:
        return "worktree path is not a regular file"
    return None


def _prune_empty(root: int, directory: Path) -> None:
    while directory.parts:
        try:
            with workspace_subdirectory(root, directory.parent) as parent:
                os.rmdir(directory.name, dir_fd=parent)
        except OSError:
            return
        directory = directory.parent


def local_delta(root: Path, plan: UploadPlan, manifest: dict[str, str], keep: frozenset[str] | set[str] = frozenset()
                ) -> tuple[list[str], list[str]]:
    """Files to (re)send and to delete on the hub so it matches the worktree again.

    `keep` are files the hub itself created and the broker imported (a task report under
    .orchestra/tasks/, say): they sit outside the upload scope, but they are not stale, so they stay
    on the hub and in the manifest. Dropping them forgot their baseline, and the next turn's
    rewrite of the same file looked like a change on both sides."""
    assert_file_policy(plan.manifest, manifest, keep)
    send = [rel for rel, digest in plan.manifest.items() if manifest.get(rel) != digest]
    drop = [rel for rel in manifest if rel not in plan.manifest and rel not in keep]
    return sorted(send), sorted(drop)


def check_refresh(snapshot: Path, manifest: dict[str, str], plan: UploadPlan,
                  send: list[str], drop: list[str], inputs: dict[str, str]) -> None:
    """Refuse to replace remote WIP when refreshing a retained conversation.

    Read the existing disk-backed return archive without applying it. Unchanged baselines
    and already delivered bytes permit retries; immutable inputs retain their existing
    restore-original contract after rejected remote edits.
    """
    affected = set(send) | set(drop)
    parents = _parents(affected)
    actual: dict[str, str] = {}
    with tarfile.open(snapshot, "r:") as archive:
        for member in _snapshot_members(archive):
            if member.isdir() and member.name in (".", "./"):
                continue
            rel = _member_path(member.name)
            if rel is None:
                raise HubWorkspaceError("hub refresh: invalid remote snapshot; copy retained")
            if rel in parents and not member.isdir():
                raise HubWorkspaceError(f"hub refresh: remote path obstruction at {rel}; copy retained")
            if _parents([rel]) & affected:
                raise HubWorkspaceError(f"hub refresh: remote directory collision at {rel}; copy retained")
            if rel not in affected:
                continue
            if not member.isreg() or rel in actual or member.size > MAX_FILE_BYTES:
                raise HubWorkspaceError(f"hub refresh: unsafe remote path at {rel}; copy retained")
            handle = archive.extractfile(member)
            if handle is None:
                raise HubWorkspaceError("hub refresh: unreadable remote snapshot; copy retained")
            with handle:
                actual[rel] = hashlib.file_digest(handle, "sha256").hexdigest()
    for rel in sorted(affected):
        desired = plan.manifest.get(rel) if rel in send else None
        if rel in send and inputs.get(rel) == desired:
            continue
        if actual.get(rel) not in (manifest.get(rel), desired):
            raise HubWorkspaceError(f"hub refresh: remote WIP conflict at {rel}; copy and history retained")


def refresh_source(root: Path, branch: str, base: str) -> str:
    """Optionally fast-forward a bound worker before planning its own upload.

    Never reset/rebase committed work or stash WIP. Divergence and local changes skip
    this optimization visibly; an independent follow-up can use the existing branch.
    Git/binding failures and collisions in an attempted fast-forward still refuse.
    Direct/plain-directory callers without a worker binding keep their upload contract.
    """
    from app import workspace

    if not base or not branch:
        raise HubWorkspaceError("hub source refresh: missing worker branch/base binding; nothing uploaded")
    repository = _git_out(root, "rev-parse", "--is-inside-work-tree")
    if repository is None:
        raise HubWorkspaceError("hub source refresh: cannot inspect Git source; nothing uploaded")
    if repository.returncode:
        if not any(os.path.lexists(parent / ".git") for parent in (root.resolve(), *root.resolve().parents)):
            return ""
        raise HubWorkspaceError("hub source refresh: invalid Git metadata; nothing uploaded")
    repo = workspace._resolve_repo(str(root), str(root))
    with workspace.repo_mutation_lock(repo):
        try:
            actual_branch, head = workspace.inspect_worktree_identity(str(root))
            target = workspace._resolve_commit_oid(repo, f"refs/heads/{base}")
            if actual_branch != branch:
                raise HubWorkspaceError("hub source refresh: worker branch changed; nothing uploaded")
            for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
                done = _git_out(root, "rev-parse", "--git-path", marker)
                if done is None or done.returncode:
                    raise HubWorkspaceError("hub source refresh: cannot inspect Git operation state")
                path = Path(os.fsdecode(done.stdout).strip())
                if not path.is_absolute():
                    path = root / path
                if path.exists():
                    raise HubWorkspaceError(f"hub source refresh: {marker} in progress; nothing uploaded")
            contained = _git_out(root, "merge-base", "--is-ancestor", target, head)
            if contained is None or contained.returncode not in (0, 1):
                raise HubWorkspaceError("hub source refresh: cannot inspect base ancestry; nothing uploaded")
            # Validate the source we will actually upload even when base refresh is
            # skipped. Target-tree collisions matter only if we attempt to install it.
            inputs = merge_inputs(root, head)
            if contained.returncode == 0:
                return ""  # already includes the base, possibly with committed worker output
            behind = _git_out(root, "merge-base", "--is-ancestor", head, target)
            if behind is None or behind.returncode not in (0, 1):
                raise HubWorkspaceError("hub source refresh: cannot inspect worker ancestry; nothing uploaded")
            status = workspace._worktree_status(root, nul=True)
            if status.returncode:
                raise HubWorkspaceError("hub source refresh: cannot inspect working tree; nothing uploaded")
            if behind.returncode == 1:
                return (f"hub: source refresh skipped ({branch} and {base} diverged); "
                        f"working on existing branch {branch} ({head[:12]}); base inputs not refreshed")
            dirty = any(record and not (record[:2] == "??" and record[3:] in inputs)
                        for record in status.stdout.split("\0"))
            if dirty:
                return ("hub: source refresh skipped (local changes retained); "
                        f"working on existing branch {branch} ({head[:12]}); base inputs not refreshed")
            merge_inputs(root, target)
            advanced = _git_out(root, "merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", target)
            if advanced is None or advanced.returncode:
                raise HubWorkspaceError(
                    "hub source refresh: fast-forward refused; preserve local files and "
                    "resolve the checkout obstruction before retrying; nothing uploaded")
            actual_branch, actual_head = workspace.inspect_worktree_identity(str(root))
            if actual_branch != branch or actual_head != target:
                raise HubWorkspaceError("hub source refresh: cannot verify updated worker identity; nothing uploaded")
        except RuntimeError as exc:
            if isinstance(exc, HubWorkspaceError):
                raise
            raise HubWorkspaceError(f"hub source refresh failed: {exc}; nothing uploaded") from exc
    return f"hub: source fast-forwarded {branch} to {base} ({target[:12]})"


# ── persistent record (resume after restart, release by worktree) ────────────────────


ACTIVE_RUN_SCHEMA_VERSION = 1
ACTIVE_RUN_PHASES = ("prepared", "may_have_sent", "watching", "finalizing")


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_json(target: Path, payload: dict, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
    open_mode = 0o600 if mode is None else mode
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, open_mode)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        _fsync_dir(target.parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def active_run_path(ws_id: str) -> Path:
    if not _WS_ID.fullmatch(ws_id or ""):
        raise ValueError(f"invalid hub workspace id: {ws_id!r}")
    return STATE_DIR / f"{ws_id}.active-run.json"


def read_active_run(ws_id: str) -> dict | None:
    if not _WS_ID.fullmatch(ws_id or ""):
        return None
    try:
        data = json.loads((STATE_DIR / f"{ws_id}.active-run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("phase") not in ACTIVE_RUN_PHASES:
        return None
    return dict(data)


def write_active_run(
    ws_id: str,
    record: dict | None = None,
    *,
    turn_id: str | None = None,
    session_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    phase: str | None = None,
    prompt_sha256: str | None = None,
    pre_cursor: int | None = None,
    started_at: str | None = None,
    updated_at: str | None = None,
) -> dict:
    target = active_run_path(ws_id)
    base = dict(record) if isinstance(record, dict) else {}
    existing = read_active_run(ws_id)
    eff_phase = phase if phase is not None else base.get("phase", "prepared")
    if eff_phase not in ACTIVE_RUN_PHASES:
        raise ValueError(f"invalid active-run phase: {eff_phase!r}")
    eff_turn_id = str(turn_id if turn_id is not None else base.get("turn_id", ""))
    if not eff_turn_id:
        raise ValueError("active-run sidecar requires non-empty turn_id")
    now = datetime.now(timezone.utc).isoformat()
    eff_started = started_at if started_at is not None else base.get("started_at")
    if not eff_started:
        if existing and existing.get("turn_id") == eff_turn_id and existing.get("started_at"):
            eff_started = existing["started_at"]
        else:
            eff_started = now
    eff_updated = updated_at if updated_at is not None else base.get("updated_at") or now
    eff_session_id = session_id if session_id is not None else base.get("session_id", "")
    eff_thread_id = thread_id if thread_id is not None else base.get("thread_id", "")
    eff_run_id = run_id if run_id is not None else base.get("run_id", "")
    eff_prompt_sha = prompt_sha256 if prompt_sha256 is not None else base.get("prompt_sha256", "")
    eff_pre_cursor = pre_cursor if pre_cursor is not None else base.get("pre_cursor", 0)
    payload = {
        "schema_version": ACTIVE_RUN_SCHEMA_VERSION,
        "turn_id": eff_turn_id,
        "session_id": str(eff_session_id or ""),
        "thread_id": str(eff_thread_id or ""),
        "run_id": str(eff_run_id or ""),
        "phase": eff_phase,
        "prompt_sha256": str(eff_prompt_sha or ""),
        "pre_cursor": int(eff_pre_cursor or 0),
        "started_at": str(eff_started),
        "updated_at": str(eff_updated),
    }
    _atomic_write_json(target, payload, mode=0o600)
    return payload


def clear_active_run(ws_id: str) -> bool:
    if not _WS_ID.fullmatch(ws_id or ""):
        return False
    target = STATE_DIR / f"{ws_id}.active-run.json"
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    _fsync_dir(target.parent)
    return True


@dataclass
class WorkspaceState:
    ws_id: str
    worktree: str
    remote_dir: str
    manifest: dict[str, str] = field(default_factory=dict)
    paths: list[str] = field(default_factory=list)
    project_id: str = ""
    thread_id: str = ""
    turns: int = 0
    hub_made: list[str] = field(default_factory=list)  # files the hub created or changed and the broker imported
    uploaded: bool = False  # the first upload reached the hub; until then the workspace is not established
    activity_pos: int = 0   # live-feed cursor: timeline position already shown
    created_at: float = field(default_factory=time.time)
    input_manifest: dict[str, str] | None = None  # immutable upload-origin untracked files; None = legacy
    file_policy_blocked: bool = False  # legacy filename-policy history, no longer an admission gate
    # Owner-requested clean start: this record is a NEW generation that never copied from a persistent
    # base or resumed a thread. `clean_start_of` names the quarantined records it was started beside; the
    # authorization lives only here, so restart and retry need no setting and cannot reach their ancestry.
    clean_start: bool = False
    clean_start_of: list[str] = field(default_factory=list)
    pending_sync: dict = field(default_factory=dict)
    # Closure retains local provenance before remote project/directory deletion.
    # Legacy records remain active until lifecycle ownership proves closure.
    archived: bool = False
    remote_released: bool = False
    ephemeral_project: bool | None = None
    artifact_warnings: list[list[str]] = field(default_factory=list)
    # Scratch and unfinished ACK copies cannot become regular sessions.
    # An acknowledged copy defers archival until a regular turn succeeds.
    compact_recovery: str = ""

    def assert_file_policy(self) -> None:
        assert_file_policy(self.manifest, self.input_manifest or {}, self.hub_made)

    @staticmethod
    def new_id() -> str:
        return f"hub-{uuid.uuid4().hex[:16]}"

    def path(self) -> Path:
        return STATE_DIR / f"{self.ws_id}.json"

    def save(self) -> None:
        payload = {
            k: v for k, v in self.__dict__.items()
            if not (k == "ephemeral_project" and v is None)
            and not (k == "compact_recovery" and v == "")
        }
        _atomic_write_json(self.path(), payload)

    @classmethod
    def load(cls, ws_id: str) -> "WorkspaceState | None":
        if not _WS_ID.match(ws_id or ""):
            return None
        try:
            data = json.loads((STATE_DIR / f"{ws_id}.json").read_text())
            if not isinstance(data, dict):
                return None
            known = {f.name for f in dataclass_fields(cls)}
            return cls(**{k: v for k, v in data.items() if k in known})
        except (OSError, ValueError, TypeError):
            return None


@dataclass
class BaseState:
    """The warm, persistent copy of one project on the hub (never touched by release or the sweep)."""

    base_id: str
    scope: str
    manifest: dict[str, str] = field(default_factory=dict)
    file_policy_blocked: bool = False

    def path(self) -> Path:
        return STATE_DIR / f"base-{self.base_id}.json"

    def save(self) -> None:
        _atomic_write_json(self.path(), dict(self.__dict__))

    @classmethod
    def load(cls, scope: str) -> "BaseState":
        base_id = base_id_for(scope)
        try:
            data = json.loads((STATE_DIR / f"base-{base_id}.json").read_text())
            if not isinstance(data, dict):
                return cls(base_id=base_id, scope=os.path.realpath(scope))
            known = {f.name for f in dataclass_fields(cls)}
            return cls(**{k: v for k, v in data.items() if k in known})
        except (OSError, ValueError, TypeError):
            return cls(base_id=base_id, scope=os.path.realpath(scope))


_BASE_LOCKS: dict[str, asyncio.Lock] = {}


async def check_workspace_file_policy(ssh: HubSsh | None, state: WorkspaceState) -> None:
    state.assert_file_policy()
    retained = WorkspaceState.load(state.ws_id)
    if retained is not None:
        retained.assert_file_policy()
    if ssh is None:
        raise HubWorkspaceError("hub workspace transport is unavailable for file-policy check")
    try:
        await ssh.assert_file_policy(state.remote_dir)
    except HubFilePolicyError:
        state.file_policy_blocked = True
        current = WorkspaceState.load(state.ws_id)
        if current is not None:
            current.file_policy_blocked = True
            current.save()
        elif not state.path().exists():
            # Retain the new incident, but never overwrite an unreadable record.
            state.save()
        raise


async def provision_from_base(ssh: HubSsh, root: Path, scope: str, plan: UploadPlan,
                              dest_dir: str) -> tuple[int, int]:
    """Make the project's warm copy on the hub match `plan` by sending only what changed, then
    copy it into the worker's own directory on the hub. Returns (files sent, files dropped).

    The base is updated and copied under one lock, so two workers of a project never see it half
    changed; each worker then edits its own copy and the base itself is never edited."""
    lock = _BASE_LOCKS.setdefault(base_id_for(scope), asyncio.Lock())
    async with lock:
        base = BaseState.load(scope)
        assert_file_policy(base.manifest, plan.manifest)
        base_dir = await ssh.base_dir_for(scope)
        await ssh.assert_file_policy(dest_dir)
        try:
            await ssh.assert_file_policy(base_dir)
        except HubFilePolicyError:
            base.file_policy_blocked = True
            base.save()
            raise
        send, drop = local_delta(root, plan, base.manifest)
        scratch = local_scratch()
        try:
            tar_path = scratch / "base.tar"
            if send:
                await asyncio.to_thread(write_tar, root, send, tar_path, plan=plan)
            else:
                # Empty archives create or repair the root through the same
                # upload operation, including when a saved base was lost.
                with tarfile.open(tar_path, "w"):
                    pass
            await ssh.put(base_dir, tar_path)
            await ssh.delete_files(base_dir, drop)
            try:
                await ssh.assert_file_policy(base_dir)
            except HubFilePolicyError:
                base.file_policy_blocked = True
                base.save()
                raise
            base.manifest = dict(plan.manifest)
            base.save()
            await ssh.copy_dir(base_dir, dest_dir)
        finally:
            rmtree_quiet(scratch)
    return len(send), len(drop)


async def drop_base(scope: str, ssh: HubSsh | None = None) -> None:
    """Turn the persistent copy of a project off for good: delete it on the hub and locally."""
    ssh = ssh or HubSsh.from_env()
    base_dir = await ssh.base_dir_for(scope)
    await ssh.run(f"rm -rf -- {shlex.quote(base_dir)}", timeout=600)
    BaseState.load(scope).path().unlink(missing_ok=True)


def states_for_worktree(worktree: str) -> list[WorkspaceState]:
    found: list[WorkspaceState] = []
    if not STATE_DIR.is_dir():
        return found
    real = os.path.realpath(worktree)
    for path in STATE_DIR.glob("hub-*.json"):
        state = WorkspaceState.load(path.stem)
        if state and os.path.realpath(state.worktree) == real:
            found.append(state)
    return found


def _parents(paths) -> set[str]:
    return {str(parent) for p in paths for parent in Path(p).parents if str(parent) != "."}


def _collides(rel: str, paths, parents: set[str]) -> bool:
    return rel in paths or rel in parents or any(str(p) in paths for p in Path(rel).parents)


def capture_inputs(root: Path, state: WorkspaceState, manifest: dict[str, str]) -> None:
    """Freeze provenance once, before a mutable upload/sync manifest can replace it.

    Old records already distinguish hub-made paths. Only uploaded paths still
    untracked in the index qualify; no directory exemption or Git ignore is used.
    """
    if state.input_manifest is not None:
        return
    repository = _git_out(root, "rev-parse", "--is-inside-work-tree")
    if repository is not None and repository.returncode:
        with workspace_directory(root) as directory:
            try:
                os.stat(".git", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                # An ancestor's metadata can indicate a missing or broken
                # checkout, but its index cannot establish input provenance.
                if not any(os.path.lexists(parent / ".git") for parent in root.absolute().parents):
                    state.input_manifest = {}
                    return
    if state.manifest:
        staged = _git_out(root, "diff", "--cached", "--quiet")
        if staged is None or staged.returncode:
            # A staged original temporarily looks tracked. Do not permanently
            # forget its provenance: retry migration after the index is clean.
            raise HubWorkspaceError("cannot establish hub input provenance with staged changes; commit or unstage first")
    done = _git_out(root, "ls-files", "--cached", "-z")
    if done is None or done.returncode:
        raise HubWorkspaceError("cannot inspect Git index for hub input provenance")
    tracked = set(done.stdout.decode("utf-8", "surrogateescape").split("\0"))
    state.input_manifest = {p: d for p, d in manifest.items()
                            if p not in tracked and p not in state.hub_made}


def merge_inputs(root: Path, *refs: str) -> dict[str, str]:
    """Return the exact unchanged input files merge may leave untracked.

    Validate every input, including missing/ignored ones which Git status cannot
    report, and both trees before reset --hard can overwrite untracked data.
    """
    inputs: dict[str, str] = {}
    for state in states_for_worktree(str(root)):
        capture_inputs(root, state, state.manifest)
        state.save()  # migrate existing live workers without another upload
        for rel, digest in (state.input_manifest or {}).items():
            if rel in inputs and inputs[rel] != digest:
                raise HubWorkspaceError(f"conflicting hub input provenance: {rel}")
            inputs[rel] = digest
    if not inputs:
        return inputs
    for rel, digest in inputs.items():
        full = root / rel
        try:
            regular = stat.S_ISREG(full.lstat().st_mode)
            # Parent symlinks are changes too, even when they point inside root.
            direct = full.resolve() == full.absolute()
            unchanged = regular and direct and sha256_file(full) == digest
        except OSError:
            unchanged = False
        if not unchanged:
            raise HubWorkspaceError(f"hub input changed or missing: {rel}; restore the uploaded original")
    for ref in refs:
        done = _git_out(root, "ls-tree", "-r", "--name-only", "-z", ref)
        if done is None or done.returncode:
            raise HubWorkspaceError("cannot inspect merge trees for hub input collisions")
        tree = set(done.stdout.decode("utf-8", "surrogateescape").split("\0")) - {""}
        parents = _parents(tree)
        for rel in inputs:
            if _collides(rel, tree, parents):
                raise HubWorkspaceError(f"hub input/output path collision in merge tree: {rel}")
    return inputs


# ── git commit of imported work ──────────────────────────────────────────────────────


def commit_sync(root: Path, changed: list[str], deleted: list[str], message: str
                ) -> tuple[str, list[tuple[str, str]]]:
    """Commit the imported paths on the worker's own branch; returns (short SHA or '', paths that
    could not be staged with the reason). One unstageable path never costs the rest of the turn.

    `--sparse` lets git stage files the hub created outside the worker's sparse-checkout cone
    (a plain `git add` refuses them and used to abort the whole commit). The author comes from
    git config — never overridden."""
    paths = sorted(set(changed) | set(deleted))
    if not paths:
        return "", []
    from app.workspace import WorktreeRemovalError, bounded_git_env

    try:
        with workspace_directory(root):
            env = bounded_git_env(root)
    except (OSError, WorktreeRemovalError) as error:
        raise HubWorkspaceError(f"cannot stage Hub changes: {error}") from error
    base = ["git", "-C", str(root)]

    def run(*args: str, timeout: int) -> subprocess.CompletedProcess:
        return subprocess.run(base + list(args), env=env, capture_output=True, text=True, timeout=timeout)

    def add(batch: list[str]) -> subprocess.CompletedProcess:
        return run("add", "-A", "--sparse", "--", *batch, timeout=120)

    staged, failed = paths, []
    if add(paths).returncode != 0:
        # A failed batch can still stage deletions. Re-adding those paths then
        # fails because they are absent from both the index and the worktree.
        removed = set()
        if deleted:
            done = run("diff", "--cached", "--name-only", "--diff-filter=D", "-z", "--", *deleted, timeout=30)
            if done.returncode != 0:
                raise HubWorkspaceError(f"cannot inspect staged hub deletions: {(done.stderr or done.stdout).strip()[-300:]}")
            removed = set(done.stdout.split("\0")) - {""}
        staged = []
        for path in paths:
            if path in removed:
                staged.append(path)
                continue
            done = add([path])
            if done.returncode == 0:
                staged.append(path)
            else:
                failed.append((path, (done.stderr or done.stdout).strip().splitlines()[-1][:200]
                               if (done.stderr or done.stdout).strip() else "git add refused it"))
    # A scanner-refused commit can leave new outputs staged. Deleting one on
    # the next import makes add -A remove it from the index; commit --only then
    # refuses that now-unknown path. Only an absent deletion with neither an
    # index entry nor a cached change is a no-op. Cached deletions still carry
    # HEAD-tracked paths, even when rename detection would pair them with adds.
    missing = [path for path in deleted if not os.path.lexists(root / path)]
    if missing:
        known = set()
        for args in (["ls-files", "--cached", "-z"],
                     ["diff", "--cached", "--name-only", "--no-renames", "-z"]):
            done = run(*args, "--", *missing, timeout=30)
            if done.returncode != 0:
                raise HubWorkspaceError(f"cannot inspect hub deletion paths: {(done.stderr or done.stdout).strip()[-300:]}")
            known.update(done.stdout.split("\0"))
        noop = set(missing) - known
        staged = [path for path in staged if path not in noop]
        failed = [(path, reason) for path, reason in failed if path not in noop]
    if not staged:
        return "", failed
    done = run("commit", "-m", message, "--only", "--", *staged, timeout=300)
    if done.returncode != 0:
        raise HubWorkspaceError(f"git commit failed: {(done.stderr or done.stdout).strip()[-300:]}")
    sha = run("rev-parse", "--short", "HEAD", timeout=30).stdout.strip()
    return sha, failed


# ── lifecycle ────────────────────────────────────────────────────────────────────────


def _gone(exc: Exception) -> bool:
    return "not_found" in str(exc) or "not found" in str(exc).lower()


async def _project_listed(mcp, project_id: str) -> bool:
    cursor = None
    while True:
        args = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        page = await mcp.tool_call("t3_project_list", args)
        if any(p.get("id") == project_id for p in page.get("projects", [])):
            return True
        cursor = page.get("nextCursor")
        if cursor is None:
            return False


async def verify_released(state: WorkspaceState, mcp, ssh: HubSsh | None, *, wait: float = 20) -> list[str]:
    """Problems left on the hub for this workspace: [] means nothing is visible any more."""
    problems: list[str] = []
    deadline = time.monotonic() + wait
    while True:
        problems = []
        if state.project_id and await _project_listed(mcp, state.project_id):
            problems.append("project still listed")
        if state.thread_id:
            try:
                await mcp.tool_call("t3_thread_read", {"threadId": state.thread_id, "view": "messages", "limit": 1})
                problems.append("thread still readable")
            except Exception as exc:   # noqa: BLE001 - only "not found" counts as gone
                if not _gone(exc):
                    problems.append(f"thread check failed: {exc}")
        if not problems or time.monotonic() > deadline:
            break
        await asyncio.sleep(2)
    if ssh is not None:
        names = {name for name, _ in await ssh.list_workspaces()}
        if state.ws_id in names:
            problems.append("workspace directory still present")
    return problems


def assert_archive_ready(state: WorkspaceState) -> None:
    state.assert_file_policy()
    if state.pending_sync:
        raise HubWorkspaceError("Hub archive blocked: pending sync must recover before close")


async def archive_workspace(state: WorkspaceState, ssh: HubSsh | None = None, mcp=None) -> None:
    """Archive local metadata, then delete the closed remote project and directory.

    Repeated archive is idempotent, including retry after a lost remote reply.
    Pending import/report work must recover through its owner before closure.
    """
    state = WorkspaceState.load(state.ws_id) or state
    assert_archive_ready(state)
    if state.archived:
        if not state.remote_released:
            await _delete_archived_remote(state, ssh, mcp)
        return
    await check_workspace_file_policy(ssh, state)
    if state.thread_id:
        if mcp is None:
            raise HubWorkspaceError("Hub archive blocked: Hub client unavailable")
        await mcp.tool_call("t3_thread_interrupt", {"threadId": state.thread_id})
        stopped = await mcp.tool_call("t3_thread_wait", {"threadId": state.thread_id, "timeoutMs": 10_000})
        if (not isinstance(stopped, dict) or stopped.get("timedOut")
                or stopped.get("status") not in {"idle", "completed", "failed", "interrupted", "cancelled", "rolled_back"}):
            raise HubWorkspaceError("Hub archive blocked: thread termination is not confirmed")
        await mcp.tool_call("t3_thread_organize", {"threadId": state.thread_id, "action": "archive"})
    # A sync/report may have reached the broker during those remote awaits.
    # Never replace its new journal/provenance with our pre-interrupt snapshot.
    latest = WorkspaceState.load(state.ws_id)
    if latest is None:
        raise HubWorkspaceError("Hub archive blocked: current workspace record is unavailable")
    if ((latest.worktree, latest.remote_dir, latest.project_id, latest.thread_id)
            != (state.worktree, state.remote_dir, state.project_id, state.thread_id)):
        raise HubWorkspaceError("Hub archive blocked: workspace identity changed")
    assert_archive_ready(latest)
    latest.archived = True
    latest.save()
    await _delete_archived_remote(latest, ssh, mcp)


def _is_unsupported_tool_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("unknown tool", "not found tool", "not available", "unsupported"))


async def _read_hub_project_meta(mcp, project_id: str) -> tuple[dict | None, bool]:
    """Return (project_meta, already_gone) for project_id using t3_project_read / t3_project_list."""
    try:
        res = await mcp.tool_call("t3_project_read", {"projectId": project_id})
        if isinstance(res, dict):
            proj = res.get("project") if isinstance(res.get("project"), dict) else res
            if isinstance(proj, dict) and (proj.get("id") or proj.get("workspaceRoot") or proj.get("title")):
                return proj, False
        return None, False
    except Exception as exc:
        if _gone(exc) and not _is_unsupported_tool_error(exc):
            return None, True
        if not _is_unsupported_tool_error(exc):
            raise
    cursor = None
    while True:
        args = {"limit": 100, **({"cursor": cursor} if cursor else {})}
        page = await mcp.tool_call("t3_project_list", args)
        for proj in page.get("projects", []) if isinstance(page, dict) else []:
            if isinstance(proj, dict) and proj.get("id") == project_id:
                return proj, False
        cursor = page.get("nextCursor") if isinstance(page, dict) else None
        if cursor is None:
            return None, True


async def _cleanup_project_or_archive_thread(state: WorkspaceState, mcp) -> str:
    """Delete ephemeral hub-* T3 projects; for non-ephemeral projects archive only the thread."""
    if not state.project_id or mcp is None:
        return "skipped"
    if state.ephemeral_project is False:
        if state.thread_id:
            try:
                await mcp.tool_call("t3_thread_organize", {"threadId": state.thread_id, "action": "archive"})
            except Exception as error:
                if not _gone(error):
                    raise
        logger.warning("Refusing to delete non-ephemeral Hub project %s; archived thread %s only",
                       state.project_id, state.thread_id)
        return "thread_archived"
    if is_ephemeral_hub_dir(state.remote_dir):
        meta, gone = await _read_hub_project_meta(mcp, state.project_id)
        if gone:
            return "already_gone"
        if meta is not None and not is_ephemeral_hub_project(meta, expected_remote_dir=state.remote_dir):
            if state.thread_id:
                try:
                    await mcp.tool_call("t3_thread_organize", {"threadId": state.thread_id, "action": "archive"})
                except Exception as error:
                    if not _gone(error):
                        raise
            logger.warning(
                "Refusing to delete non-ephemeral Hub project %s (title=%r, root=%r); archived thread %s only",
                state.project_id, meta.get("title"), meta.get("workspaceRoot"), state.thread_id,
            )
            return "thread_archived"
    try:
        await mcp.tool_call("t3_project_delete", {"projectId": state.project_id, "force": True})
    except Exception as error:
        if not _gone(error):
            raise
    return "deleted"


async def _delete_archived_remote(state: WorkspaceState, ssh: HubSsh | None, mcp) -> None:
    assert_archive_ready(state)
    if not state.archived or not _WS_ID.fullmatch(state.ws_id):
        raise HubWorkspaceError("Hub remote deletion requires an archived workspace")
    ssh = ssh or HubSsh.from_env()
    if ssh is None or mcp is None:
        raise HubWorkspaceError("Hub archive cleanup pending: transports unavailable")
    # remove() independently validates installation root and exact hub-* directory.
    if state.project_id:
        await _cleanup_project_or_archive_thread(state, mcp)
    await ssh.remove(state.remote_dir)
    state.remote_released = True
    state.save()
    scrub = getattr(ssh, "scrub_traces", None)
    if callable(scrub):
        await scrub(state.ws_id, state.thread_id)
        mark_traces_scrubbed(state.ws_id)


async def release_workspace(state: WorkspaceState, ssh: HubSsh | None = None, mcp=None) -> None:
    """Explicit purge only: remove everything the task left on the hub, then prove it is gone.

    T3 `project.delete(force)` deletes every live and archived thread of the project; the hub then
    purges their messages, turn items and attachments (only an id/title tombstone stays in its
    own event store). What T3 does not own — the workspace directory and the providers' own
    transcripts — is removed here. The local record is deleted only after the check passes."""
    state.assert_file_policy()
    ssh = ssh or HubSsh.from_env()
    if ssh is not None and state.remote_dir:
        await check_workspace_file_policy(ssh, state)
    errors: list[str] = []
    if mcp is not None:
        if state.thread_id:
            try:
                await mcp.tool_call("t3_thread_interrupt", {"threadId": state.thread_id})
            except Exception:   # noqa: BLE001 - an idle or already gone thread is fine
                pass
        if state.project_id:
            try:
                await mcp.tool_call("t3_project_delete", {"projectId": state.project_id, "force": True})
            except Exception as exc:   # noqa: BLE001
                if not _gone(exc):
                    errors.append(f"project: {exc}")
    else:
        errors.append("Hub client unavailable: project and threads not deleted")
    if ssh is not None:
        for what, action in (("directory", lambda: ssh.remove(state.remote_dir)),
                             ("traces", lambda: ssh.scrub_traces(state.ws_id, state.thread_id))):
            try:
                await action()
            except HubWorkspaceError as exc:
                errors.append(f"{what}: {exc}")
    if not errors and mcp is not None:
        errors += [f"verify: {p}" for p in await verify_released(state, mcp, ssh)]
    if errors:
        raise HubWorkspaceError("hub cleanup incomplete: " + "; ".join(errors))
    state.path().unlink(missing_ok=True)
    state.path().with_suffix(".sync.tar").unlink(missing_ok=True)
    state.path().with_suffix(".sync.tmp").unlink(missing_ok=True)
    clear_active_run(state.ws_id)


def local_scratch() -> Path:
    return Path(tempfile.mkdtemp(prefix="hub-sync-"))


def rmtree_quiet(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _traces_scrubbed_path() -> Path:
    return STATE_DIR / ".traces_scrubbed.json"


def _load_traces_scrubbed() -> set[str]:
    try:
        raw = json.loads(_traces_scrubbed_path().read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {str(item) for item in raw if _WS_ID.fullmatch(str(item))}
    except (OSError, ValueError, TypeError):
        pass
    return set()


def is_traces_scrubbed(ws_id: str) -> bool:
    return bool(_WS_ID.fullmatch(ws_id or "")) and ws_id in _load_traces_scrubbed()


def mark_traces_scrubbed(ws_id: str) -> None:
    if not _WS_ID.fullmatch(ws_id or ""):
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    items = _load_traces_scrubbed()
    if ws_id in items:
        return
    items.add(ws_id)
    target = _traces_scrubbed_path()
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(items)), encoding="utf-8")
    os.replace(tmp, target)
