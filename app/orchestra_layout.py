"""Forced, recoverable migration of project-local Orchestra state to .orchestra/."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from app import private_folder
from app.workspace import repo_mutation_lock

logger = logging.getLogger("orchestra_layout")


# LEGACY_PATH_FIXTURE: old roots are one-way migration sources, never read fallbacks.
OLD_TO_NEW = {
    "kb": (Path("docs/kb"), Path(".orchestra/kb")),
    "tasks": (Path("docs/tasks"), Path(".orchestra/tasks")),
    "workers": (Path("docs/workers"), Path(".orchestra/workers")),
    "archive": (Path("docs/archive"), Path(".orchestra/archive")),
}
LAYOUT_FILE = Path(".orchestra/layout.json")
JOURNAL_FILE = Path(".orchestra/.layout-migration.json")
_LEGACY_LAYOUT_ROOTS = (
    Path("docs/kb"),
    Path("docs/tasks"),
    Path("docs/workers"),
    Path("docs/archive"),
    Path("pipelines"),
)
_CORE_PIPELINE_MARKER = Path(".orchestra/pipelines/default/pipeline.yaml")


def _has_legacy_layout_roots(repository: Path) -> bool:
    return any(
        (repository / rel).exists() or (repository / rel).is_symlink()
        for rel in _LEGACY_LAYOUT_ROOTS
    )


def _is_gitignored_path(repository: Path, relpath: str) -> bool:
    result = _run(repository, "check-ignore", "-q", "--", relpath, check=False)
    return result.returncode == 0


def _validate_layout_json(layout_file: Path, *, require_present_dirs: set[str] | None = None) -> list[str] | None:
    try:
        value = json.loads(layout_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    managed = value.get("managed_paths") if isinstance(value, dict) else None
    if (
        isinstance(value, dict)
        and value.get("schema_version") == 1
        and value.get("layout") == ".orchestra"
        and isinstance(managed, list)
        and all(isinstance(item, str) for item in managed)
        and set(managed) <= set(OLD_TO_NEW)
    ):
        if require_present_dirs is not None and not (set(managed) <= require_present_dirs):
            return None
        return sorted(set(managed))
    return None


def resolve_layout_file(repository: Path) -> Path | None:
    """Locate `.orchestra/layout.json` directly, via private overlay, or via base checkout when gitignored.

    Unmigrated repositories or linked worktrees carrying legacy `docs/*` / `pipelines` roots
    never fall back to an external layout file.
    """
    direct = repository / LAYOUT_FILE
    if direct.is_file():
        return direct
    if _has_legacy_layout_roots(repository):
        return None
    from app.overlay import overlay_layout_file

    overlay_path = overlay_layout_file(repository)
    if overlay_path is not None and overlay_path.is_file():
        return overlay_path
    base = _base_checkout(repository)
    if base != repository:
        base_layout = base / LAYOUT_FILE
        if base_layout.is_file() and _is_gitignored_path(repository, LAYOUT_FILE.as_posix()):
            return base_layout
    return None


def is_gitignored_public_core_layout(repository: Path) -> bool:
    """True for a clean public core checkout/worktree whose `.orchestra/layout.json` is gitignored."""
    if _has_legacy_layout_roots(repository):
        return False
    if not (repository / _CORE_PIPELINE_MARKER).is_file():
        return False
    return _is_gitignored_path(repository, LAYOUT_FILE.as_posix())


def has_effective_layout(repository: Path) -> bool:
    """True when `repository` has a valid direct, overlay, base-gitignored, or public-core layout."""
    if resolve_layout_file(repository) is not None:
        return True
    return is_gitignored_public_core_layout(repository)


def _run(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return result


def _run_bytes(
    repo: Path, *args: str, check: bool = True, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input_bytes,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail or f'exit {result.returncode}'}")
    return result


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ) + "\n"


def _repair_command(repository: Path) -> str:
    script = Path(__file__).resolve().parents[1] / "scripts" / "migrate_orchestra_layout.py"
    return " ".join(
        shlex.quote(value)
        for value in (sys.executable, str(script), "--repair", str(repository.resolve()))
    )


def _base_checkout(repository: Path) -> Path:
    """The checkout holding the shared Git objects, not a linked worktree's own directory.

    A worker's worktree branches off `base_branch` on every auto-switch; a branch created
    there is throwaway. When the branch content is missing .orchestra/layout.json, that fact
    describes `base_branch` itself, not the worktree — repairing the worktree only fixes the
    abandoned branch and the very next auto-switch reproduces the same failure (V-611,
    project seedon: three such throwaway repairs, commits 86e5291/ccb0a93/0dfaad4).
    """
    result = _run(repository, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
    if result.returncode != 0:
        return repository
    common_dir = Path(result.stdout.strip())
    if common_dir.name != ".git":
        return repository
    base = common_dir.parent
    if base == repository or not base.is_dir():
        return repository
    return base


class LayoutMigrationError(RuntimeError):
    def __init__(
        self, code: str, repository: Path, detail: str, repair_command: str = "",
        *, resolve_base: bool = True,
    ) -> None:
        self.code = code
        self.repository = repository.resolve()
        if code == "ORCHESTRA_LAYOUT_MISSING" and resolve_base:
            self.repository = _base_checkout(self.repository)
        self.repair_command = repair_command or _repair_command(self.repository)
        super().__init__(
            f"{code}: {detail}; repository={self.repository}; repair: {self.repair_command}"
        )


def _raise(
    code: str, repository: Path, detail: str, repair_command: str = ""
) -> None:
    raise LayoutMigrationError(code, repository, detail, repair_command)


def _git_root(repository: Path) -> Path:
    repository = Path(repository).expanduser().resolve()
    result = _run(repository, "rev-parse", "--show-toplevel", check=False)
    if result.returncode != 0:
        _raise("ORCHESTRA_LAYOUT_GIT_ERROR", repository, "repository is not a Git checkout")
    observed = Path(result.stdout.strip()).resolve()
    if observed != repository:
        _raise(
            "ORCHESTRA_LAYOUT_GIT_ERROR",
            repository,
            f"repository must be its Git top-level ({observed})",
        )
    return repository


def _layout_state(
    repository: Path, *, ignore_journal: bool = False
) -> tuple[str, list[str]]:
    old = {name for name, (source, _) in OLD_TO_NEW.items() if (repository / source).exists()}
    new = {name for name, (_, target) in OLD_TO_NEW.items() if (repository / target).exists()}
    layout_file = repository / LAYOUT_FILE
    journal = repository / JOURNAL_FILE
    if layout_file.is_file() and not old and (ignore_journal or not journal.exists()):
        managed_valid = _validate_layout_json(layout_file, require_present_dirs=new)
        if managed_valid is not None:
            return "current", managed_valid
        return "partial", sorted(new)
    if not old and (ignore_journal or not journal.exists()):
        external_layout = resolve_layout_file(repository)
        if external_layout is not None and external_layout != layout_file:
            if _validate_layout_json(external_layout) is not None:
                return "current", sorted(new)
            return "partial", sorted(new)
        if is_gitignored_public_core_layout(repository):
            return "current", sorted(new)
    if (journal.exists() and not ignore_journal) or (old and new) or (
        new and not layout_file.is_file()
    ):
        return "partial", sorted(old | new)
    if old:
        return "old", sorted(old)
    return "missing", []


def _status(repository: Path) -> tuple[str, list[str]]:
    raw = _run(repository, "status", "--porcelain=v1", "-z").stdout
    entries = [item for item in raw.split("\0") if item]
    paths: list[str] = []
    skip_source = False
    for entry in entries:
        if skip_source:
            paths.append(entry)
            skip_source = False
            continue
        paths.append(entry[3:] if len(entry) >= 4 else entry)
        if entry[:2].strip() in {"R", "C"}:
            skip_source = True
    return raw, paths


def _status_records(repository: Path) -> list[dict[str, str]]:
    raw = _run(
        repository, "status", "--porcelain=v1", "-z", "--untracked-files=all"
    ).stdout
    tokens = raw.split("\0")
    records: list[dict[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        record = {"xy": token[:2], "path": token[3:]}
        if token[:2].strip() in {"R", "C"}:
            record["original"] = tokens[index]
            index += 1
        records.append(record)
    return records


def _map_legacy_path(path: str) -> str:
    for source, target in OLD_TO_NEW.values():
        old = source.as_posix()
        if path == old or path.startswith(old + "/"):
            return target.as_posix() + path[len(old):]
    return path


def _sessions_table_exists(connection: Any) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone()
    return row is not None


def _ownership_scopes(repository: Path) -> tuple[str, ...]:
    """Scope spellings a session row may carry for this checkout."""
    raw = str(repository).rstrip("/")
    resolved = str(Path(repository).resolve()).rstrip("/")
    return (raw,) if raw == resolved else (raw, resolved)


def _worktree_probe(worktree: str | None) -> tuple[Path | None, str]:
    """(searchable worktree, why it is not searchable). Never guesses."""
    raw = (worktree or "").strip()
    if not raw:
        return None, "worker has no worktree"
    path = Path(raw)
    if not path.is_absolute():
        # A relative value would resolve against the service's CWD, i.e. some unrelated
        # directory, and a stray hit there would SUPPRESS a real alarm. Unchecked is the
        # honest answer; every live worktree_path observed is absolute.
        return None, f"worker worktree path is not absolute ({raw})"
    if not path.is_dir():
        return None, f"worker worktree is missing ({raw})"
    return path, ""


def _ownership_attention(
    name: str, before: list[str], after: list[str], repository: Path,
    worktree: str | None = None,
) -> list[dict[str, Any]]:
    """Owned paths a human still has to decide about after the mapping ran.

    Silence is indistinguishable from "checked and fine", so every entry the migration
    could not repair is named with its worker.

    Existence is asked of BOTH the worker's worktree and the checkout, and the path
    counts as real if either has it. Each tree alone produces a false alarm biased
    against normal behaviour, in opposite directions (#482):
      - checkout only — a worker creates its task directory in its OWN tree, and it
        reaches `main` only after a merge. The more disciplined the worker (nothing
        merged half-done), the more reliably it is accused; measured on `painter-canvas`,
        which was writing into `.orchestra/tasks/88` while we reported it missing.
      - worktree only — a worker branched before a directory appeared still owns it
        legitimately and will create it on write. Measured: 8 live paths exist in the
        checkout and not in the worker's branch (`mobile-os-strategy` → `.orchestra/tasks/2`).
    Filesystem, not `git ls-tree`: the worktree also holds work that is not committed
    yet, which is exactly the state the false alarm fired on.
    """
    searchable, unsearchable_reason = _worktree_probe(worktree)
    entries: list[dict[str, Any]] = []
    for original, mapped in zip(before, after):
        in_checkout = (repository / mapped).exists()
        in_worktree = bool(searchable and (searchable / mapped).exists())
        legacy_unmapped = mapped == original and original.startswith("docs/")
        if in_checkout or in_worktree:
            if not legacy_unmapped:
                continue
            exists: bool | None = True
        elif unsearchable_reason:
            # Not "missing": one of the two trees was never searched, and saying which
            # is the difference between a fact and a guess.
            exists = None
        else:
            exists = False
        if legacy_unmapped and exists is None:
            # Both facts matter and neither may swallow the other: it is a legacy leftover
            # AND we never searched the tree where it would live.
            reason = (
                "legacy path outside the migrated roots; left verbatim — "
                f"{unsearchable_reason}, worktree unchecked"
            )
        elif legacy_unmapped:
            reason = "legacy path outside the migrated roots; left verbatim"
        elif exists is None:
            reason = f"{unsearchable_reason}; absent from the checkout, worktree unchecked"
        else:
            reason = (
                "path was rewritten but exists in neither the worker's worktree nor the checkout"
                if mapped != original
                else "path exists in neither the worker's worktree nor the checkout"
            )
        entries.append(
            {"session": name, "path": mapped, "exists": exists, "reason": reason}
        )
    return entries


CERTAINLY_RESIDENT_STATUSES = ("running", "waiting")


def _is_resident(row: Any, live_session_ids: frozenset[str] | None) -> bool:
    """Is a live session object holding this row in the server's memory?

    A resident session republishes its FULL in-memory snapshot later
    (`_persist_loop` → `save_session`, an upsert over every column), so a repair
    written straight to SQLite is silently reverted by the worker's next save.
    Reporting such a row as repaired is a report of work that was not done.

    Only the server process knows what it holds, so the caller states it:
    `migrate_registered_project_layouts` passes an empty set because the layout hook
    provably runs before `auto_resume_all()`. `None` means the caller could not know —
    the CLI is a separate process — and then residency is inferred from status, which
    is a conservative approximation, not proof: `running`/`waiting` is certainly
    resident, while an `idle` row may still be held (named as a gap in the report).
    """
    if live_session_ids is not None:
        return row["id"] in live_session_ids
    return (row["status"] or "") in CERTAINLY_RESIDENT_STATUSES


def migrate_session_ownership(
    repository: Path, *, apply: bool = True,
    live_session_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Repoint live `sessions` ownership at the migrated `.orchestra/` paths.

    Ownership has two owners — the `sessions.owned_dirs` column and the
    "## Directory ownership" block inside the stored prompt — and repairing only
    the column leaves the worker reading the old paths. Both move here, through
    the same `_map_legacy_path` that moved the files, so a root the migration did
    not touch is never invented (see `_ownership_attention`).
    """
    from app.db import _conn
    from app.manager import replace_ownership_block
    from app.workspace import parse_owned_dirs

    repository = Path(repository)
    scopes = _ownership_scopes(repository)
    plan: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    with _conn() as connection:
        if not _sessions_table_exists(connection):
            return {
                "status": "skipped",
                "reason": "sessions table is absent",
                "changed": 0,
                "plan": [],
                "attention": [],
                "attention_count": 0,
                "deferred": [],
                "deferred_count": 0,
                "applied": False,
            }
        placeholders = ",".join("?" for _ in scopes)
        rows = connection.execute(
            "SELECT id,name,status,owned_dirs,system_prompt,prompt_overlay,worktree_path "
            "FROM sessions "
            f"WHERE scope IN ({placeholders}) AND status IN ('idle','running','waiting') "
            "AND owned_dirs IS NOT NULL AND trim(owned_dirs)!='' ORDER BY name",
            scopes,
        ).fetchall()
        # Every live row is mapped first, because a rewrite is only safe against the
        # POST-migration picture: if one worker owns `docs/tasks/1` while another already
        # owns `.orchestra/tasks/1`, rewriting the first hands the same directory to both
        # and silently widens a write boundary. Mapping row-by-row cannot see that.
        mapped_rows = [
            (row, parse_owned_dirs(row["owned_dirs"]),
             [_map_legacy_path(item) for item in parse_owned_dirs(row["owned_dirs"])])
            for row in rows
        ]
        for row, before, after in mapped_rows:
            if not before:
                continue
            attention.extend(
                _ownership_attention(
                    row["name"], before, after, repository, row["worktree_path"]
                )
            )
            if after == before:
                continue
            if _is_resident(row, live_session_ids):
                # Writing here would be reverted by the worker's next save, so the row is
                # NOT counted as changed. Option chosen over repairing through the live
                # session: the restart path is already correct and costs nothing extra.
                deferred.append({
                    "session": row["name"],
                    "id": row["id"],
                    "status": row["status"],
                    "before": before,
                    "after": after,
                    "reason": "session is live in the server's memory; a direct write is "
                              "reverted by its next save. Repaired at the next restart — "
                              "the layout hook runs before auto_resume_all",
                })
                continue
            system_prompt, prompt_found = replace_ownership_block(
                row["system_prompt"] or "", before, after
            )
            overlay = row["prompt_overlay"]
            if overlay is None:
                # A NULL overlay is not an owner that was successfully rewritten — it is
                # one that does not exist. Only `system_prompt` can carry the block here.
                new_overlay, overlay_found = None, False
            else:
                new_overlay, overlay_found = replace_ownership_block(
                    overlay, before, after
                )
            # Only ONE of the two carries authority, and it is the one `assemble_prompt`
            # reads: a non-NULL overlay wins there and `owned_dirs` is not consulted at
            # all, so repairing `system_prompt` while the overlay keeps the old block
            # leaves the worker with the stale boundary — or with none.
            if not (overlay_found if overlay is not None else prompt_found):
                # The authoritative owner does not carry the generated block, so there is
                # nothing to rewrite there. Migrating the column alone would look fixed
                # and leave the agent reading the old path — name it instead.
                attention.append({
                    "session": row["name"],
                    "path": ", ".join(before),
                    "exists": True,
                    "reason": "stored prompt has no generated ownership block; "
                              "column left verbatim for manual repair",
                })
                continue
            plan.append(
                {
                    "session": row["name"],
                    "id": row["id"],
                    "status": row["status"],
                    "before": before,
                    "after": after,
                    "prompt_changed": system_prompt != (row["system_prompt"] or ""),
                    "overlay_changed": new_overlay != overlay,
                }
            )
            if apply:
                connection.execute(
                    "UPDATE sessions SET owned_dirs=?, system_prompt=?, prompt_overlay=? "
                    "WHERE id=?",
                    (
                        json.dumps(after) if after else "",
                        system_prompt,
                        new_overlay,
                        row["id"],
                    ),
                )
    return {
        "status": "ok",
        "repository": str(repository),
        "changed": len(plan),
        "plan": plan,
        "attention": attention,
        "attention_count": len(attention),
        "deferred": deferred,
        "deferred_count": len(deferred),
        "applied": bool(apply),
    }


def _isolated_session_ownership(
    repository: Path, live_session_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Ownership repair that cannot stop the fleet migration — or the server.

    `migrate_registered_project_layouts` runs from `app/main.py` lifespan for every
    registered project, and `migrate_registered_projects` only isolates
    `LayoutMigrationError`. A raw `sqlite3.OperationalError` ("database is locked" is
    reachable: the live server holds the same file) raised from an ownership repair
    would escape into lifespan and stop the whole platform booting, for every project,
    over a repair that is retried for free on the next start. So the failure is
    recorded and logged instead of thrown; the files have already moved correctly.
    """
    try:
        return migrate_session_ownership(
            repository, live_session_ids=live_session_ids
        )
    except Exception as exc:  # noqa: BLE001 — deliberately broad, see docstring
        logger.error(
            "session ownership repair failed for %s: %s: %s",
            repository, type(exc).__name__, exc,
        )
        return {
            "status": "failed",
            "repository": str(repository),
            "error": f"{type(exc).__name__}: {exc}",
            "changed": 0,
            "plan": [],
            "attention": [],
            "attention_count": 0,
            "deferred": [],
            "deferred_count": 0,
            "applied": False,
        }


def _mapped_status_records(records: list[dict[str, str]]) -> list[dict[str, str]]:
    mapped = []
    for record in records:
        item = {**record, "path": _map_legacy_path(record["path"])}
        if "original" in item:
            item["original"] = _map_legacy_path(item["original"])
        mapped.append(item)
    return sorted(mapped, key=lambda item: (item["path"], item["xy"], item.get("original", "")))


def _preserve_journal_path(repository: Path) -> Path:
    raw = _run(repository, "rev-parse", "--git-path", "orchestra-layout-preserve.json").stdout
    path = Path(raw.strip())
    return path.resolve() if path.is_absolute() else (repository / path).resolve()


def _write_preserve_journal(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(_canonical_json(value), encoding="utf-8")
    temporary.replace(path)


def _tree_entry(repository: Path, tree: str, path: str) -> tuple[str, str, str] | None:
    raw = _run_bytes(repository, "ls-tree", "-z", tree, "--", path).stdout
    if not raw:
        return None
    metadata, observed = raw.rstrip(b"\0").split(b"\t", 1)
    if observed.decode("utf-8") != path:
        raise RuntimeError(f"git tree returned an unexpected path for {path}")
    mode, object_type, blob = metadata.decode("ascii").split()
    return mode, object_type, blob


def _diff_paths(repository: Path, before: str, after: str) -> list[str]:
    raw = _run_bytes(
        repository, "diff", "--name-only", "-z", "--no-renames", before, after
    ).stdout
    return [item.decode("utf-8") for item in raw.split(b"\0") if item]


def _set_index_entry(
    repository: Path, path: str, entry: tuple[str, str, str] | None
) -> None:
    if entry is None:
        _run(repository, "update-index", "--force-remove", "--", path)
        return
    mode, object_type, blob = entry
    if object_type not in {"blob", "commit"}:
        raise RuntimeError(f"unsupported index object type for {path}: {object_type}")
    _run(repository, "update-index", "--add", "--cacheinfo", mode, blob, path)


def _write_worktree_entry(
    repository: Path, path: str, entry: tuple[str, str, str] | None
) -> None:
    destination = repository / path
    if entry is None:
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        return
    mode, object_type, blob = entry
    if object_type != "blob":
        raise RuntimeError(f"cannot restore worktree object type for {path}: {object_type}")
    content = _run_bytes(repository, "cat-file", "blob", blob).stdout
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_dir():
        raise RuntimeError(f"cannot replace directory with preserved file: {path}")
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    try:
        if mode == "120000":
            temporary.symlink_to(content.decode("utf-8"))
        else:
            temporary.write_bytes(content)
            temporary.chmod(0o755 if mode == "100755" else 0o644)
        os.replace(temporary, destination)
    finally:
        if temporary.is_symlink() or temporary.is_file():
            temporary.unlink()


def _verify_restored_stash(
    repository: Path, stash_oid: str, dirty_paths: set[str], untracked_paths: list[str]
) -> None:
    expected_untracked = set(untracked_paths)
    for path in sorted(dirty_paths | expected_untracked):
        source_tree = f"{stash_oid}^3" if path in expected_untracked else stash_oid
        entry = _tree_entry(repository, source_tree, path)
        destination = repository / _map_legacy_path(path)
        if entry is None:
            if destination.exists() or destination.is_symlink():
                _raise(
                    "ORCHESTRA_LAYOUT_GIT_ERROR",
                    repository,
                    f"preserved path should be absent after restore: {path}",
                )
            continue
        mode, object_type, blob = entry
        if object_type != "blob":
            _raise(
                "ORCHESTRA_LAYOUT_GIT_ERROR",
                repository,
                f"cannot verify preserved object type for {path}: {object_type}",
            )
        expected = _run_bytes(repository, "cat-file", "blob", blob).stdout
        if mode == "120000" and destination.is_symlink():
            observed = os.fsencode(os.readlink(destination))
        elif mode != "120000" and not destination.is_symlink() and destination.is_file():
            observed = destination.read_bytes()
        else:
            observed = None
        if observed != expected:
            _raise(
                "ORCHESTRA_LAYOUT_GIT_ERROR",
                repository,
                f"preserved content changed during restore: {path} "
                f"(saved blob {blob}, mode {mode})",
            )


def _stash_ref(repository: Path, stash_oid: str) -> str | None:
    for line in _run(repository, "stash", "list", "--format=%H%x09%gd").stdout.splitlines():
        oid, ref = line.split("\t", 1)
        if oid == stash_oid:
            return ref
    return None


def _stash_oid_for_message(repository: Path, message: str) -> str | None:
    matches = []
    for line in _run(repository, "stash", "list", "--format=%H%x09%gs").stdout.splitlines():
        oid, subject = line.split("\t", 1)
        if subject.endswith(message):
            matches.append(oid)
    return matches[0] if len(matches) == 1 else None


def _untracked_stash_paths(repository: Path, stash_oid: str) -> list[str]:
    tree = f"{stash_oid}^3"
    if _run(repository, "cat-file", "-e", tree, check=False).returncode != 0:
        return []
    raw = _run_bytes(repository, "ls-tree", "-r", "-z", "--name-only", tree).stdout
    return [item.decode("utf-8") for item in raw.split(b"\0") if item]


def _expand_untracked_records(
    records: list[dict[str, str]], untracked_paths: list[str]
) -> list[dict[str, str]]:
    expanded = []
    for record in records:
        path = record["path"]
        if record["xy"] == "??" and path.endswith("/"):
            matches = [item for item in untracked_paths if item.startswith(path)]
            expanded.extend({"xy": "??", "path": item} for item in matches)
        else:
            expanded.append(record)
    return expanded


def _managed_from_stash(repository: Path, stash_oid: str) -> list[str]:
    trees = [
        tree
        for tree in (f"{stash_oid}^3", stash_oid, f"{stash_oid}^2")
        if _run(repository, "cat-file", "-e", tree, check=False).returncode == 0
    ]
    managed = []
    for name, (source, target) in OLD_TO_NEW.items():
        if (repository / source).exists() or (repository / target).exists():
            managed.append(name)
            continue
        if any(_tree_entry(repository, tree, source.as_posix()) for tree in trees):
            managed.append(name)
            continue
        if any(
            _run_bytes(repository, "ls-tree", "-r", "-z", tree, "--", source.as_posix()).stdout
            for tree in trees
        ):
            managed.append(name)
    return sorted(managed)


def _ensure_managed_placeholders(repository: Path, managed: list[str]) -> None:
    for name in managed:
        source, target = OLD_TO_NEW[name]
        if not (repository / source).exists() and not (repository / target).exists():
            (repository / source).mkdir(parents=True)


def _restore_preserved_stash(
    repository: Path, source_head: str, stash_oid: str
) -> None:
    index_tree = f"{stash_oid}^2"
    dirty_paths = set(_diff_paths(repository, source_head, index_tree))
    dirty_paths.update(_diff_paths(repository, index_tree, stash_oid))
    for path in sorted(dirty_paths):
        target = _map_legacy_path(path)
        _set_index_entry(repository, target, _tree_entry(repository, index_tree, path))
        _write_worktree_entry(repository, target, _tree_entry(repository, stash_oid, path))

    untracked_tree = f"{stash_oid}^3"
    if _run(repository, "cat-file", "-e", untracked_tree, check=False).returncode == 0:
        raw = _run_bytes(
            repository, "ls-tree", "-r", "-z", "--name-only", untracked_tree
        ).stdout
        for item in raw.split(b"\0"):
            if not item:
                continue
            path = item.decode("utf-8")
            _write_worktree_entry(
                repository,
                _map_legacy_path(path),
                _tree_entry(repository, untracked_tree, path),
            )


def _recover_preserved_dirty(
    repository: Path, preserve_journal: Path, journal: Mapping[str, Any]
) -> dict[str, Any] | None:
    source_head = str(journal.get("source_head") or "")
    stash_oid = str(journal.get("stash_oid") or "") or (
        _stash_oid_for_message(repository, str(journal.get("stash_message") or "")) or ""
    )
    before_records = list(journal.get("status_records") or [])
    if not stash_oid:
        head = _run(repository, "rev-parse", "HEAD").stdout.strip()
        observed_records = sorted(
            _status_records(repository),
            key=lambda item: (item["path"], item["xy"], item.get("original", "")),
        )
        if (
            head == source_head
            and observed_records
            == sorted(
                before_records,
                key=lambda item: (item["path"], item["xy"], item.get("original", "")),
            )
        ):
            preserve_journal.unlink()
            return None
        state, managed = _layout_state(repository)
        expected_records = _mapped_status_records(before_records)
        if state == "current" and observed_records == expected_records:
            preserve_journal.unlink()
            return {
                "status": "recovered",
                "repository": str(repository),
                "managed_paths": managed,
                "commit": head,
                "repair_command": _repair_command(repository),
                "dirty_preserved": True,
                "dirty_status_before": list(journal.get("status_short") or []),
                "dirty_status_after": _run(
                    repository, "status", "--short"
                ).stdout.splitlines(),
            }
        _raise(
            "ORCHESTRA_LAYOUT_GIT_ERROR",
            repository,
            "dirty-worktree recovery journal has no recoverable stash",
        )

    before_records = _expand_untracked_records(
        before_records, _untracked_stash_paths(repository, stash_oid)
    )
    managed = list(journal.get("managed_paths") or _managed_from_stash(repository, stash_oid))
    _ensure_managed_placeholders(repository, managed)
    phase = str(journal.get("phase") or "")
    state, _ = _layout_state(repository)
    head = _run(repository, "rev-parse", "HEAD").stdout.strip()
    if phase != "migrated":
        if head == source_head:
            residual = _status_records(repository)
            unexpected = [record for record in residual if record not in before_records]
            if unexpected:
                _raise(
                    "ORCHESTRA_LAYOUT_GIT_ERROR",
                    repository,
                    "worktree changed after the preserve snapshot; "
                    f"stash={stash_oid} unexpected={unexpected[:5]}",
                )
            result = migrate_project_layout(
                repository,
                repair=state == "partial",
                _lock=False,
                _allow_dirty=True,
            )
            managed = list(result.get("managed_paths") or [])
            head = _run(repository, "rev-parse", "HEAD").stdout.strip()
        elif state != "current":
            _raise(
                "ORCHESTRA_LAYOUT_GIT_ERROR",
                repository,
                f"cannot locate the migration commit while recovering stash={stash_oid}",
            )

    _restore_preserved_stash(repository, source_head, stash_oid)
    index_tree = f"{stash_oid}^2"
    dirty_paths = set(_diff_paths(repository, source_head, index_tree))
    dirty_paths.update(_diff_paths(repository, index_tree, stash_oid))
    _verify_restored_stash(
        repository, stash_oid, dirty_paths, _untracked_stash_paths(repository, stash_oid)
    )
    expected_records = _mapped_status_records(before_records)
    observed_records = sorted(
        _status_records(repository),
        key=lambda item: (item["path"], item["xy"], item.get("original", "")),
    )
    status_after = _run(repository, "status", "--short").stdout.splitlines()
    if observed_records != expected_records:
        _raise(
            "ORCHESTRA_LAYOUT_GIT_ERROR",
            repository,
            "dirty status changed during recovery; "
            f"stash={stash_oid} expected={expected_records[:5]} "
            f"observed={observed_records[:5]}",
        )
    stash_ref = _stash_ref(repository, stash_oid)
    if stash_ref is not None:
        _run(repository, "stash", "drop", "-q", stash_ref)
    preserve_journal.unlink()
    return {
        "status": "recovered",
        "repository": str(repository),
        "managed_paths": managed,
        "commit": head,
        "repair_command": _repair_command(repository),
        "dirty_preserved": True,
        "dirty_status_before": list(journal.get("status_short") or []),
        "dirty_status_after": status_after,
    }


def _repair_dirty_is_allowed(paths: list[str]) -> bool:
    allowed = ("docs/kb", "docs/tasks", "docs/workers", "docs/archive", ".orchestra")
    return all(path == ".gitignore" or path.startswith(allowed) for path in paths)


def _layout_file_is_staged_new(repository: Path) -> bool:
    staged = _run(
        repository,
        "diff",
        "--cached",
        "--name-status",
        "--",
        LAYOUT_FILE.as_posix(),
    ).stdout
    return any(line == f"A\t{LAYOUT_FILE.as_posix()}" for line in staged.splitlines())


def _journal_is_only_change(repository: Path, dirty_paths: list[str]) -> bool:
    return (repository / JOURNAL_FILE).is_file() and all(
        path == JOURNAL_FILE.as_posix() for path in dirty_paths
    )


def _ensure_not_ignored(repository: Path, managed: list[str]) -> None:
    gitignore = repository / ".gitignore"
    text = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    block = (
        "# Orchestra project state is canonical Git data.\n"
        "!.orchestra/\n"
        "!.orchestra/**\n"
        ".orchestra/tasks/\n"
    )
    if "!.orchestra/**\n" not in text:
        if text and not text.endswith("\n"):
            text += "\n"
        gitignore.write_text(text + block, encoding="utf-8")
    elif ".orchestra/tasks/" not in text:
        if text and not text.endswith("\n"):
            text += "\n"
        gitignore.write_text(text + ".orchestra/tasks/\n", encoding="utf-8")
    for name in managed:
        if name == "tasks":
            continue
        _, target = OLD_TO_NEW[name]
        candidate = repository / target
        files = [path for path in candidate.rglob("*") if path.is_file()]
        probe = files[0] if files else candidate
        ignored = _run(repository, "check-ignore", str(probe.relative_to(repository)), check=False)
        if ignored.returncode == 0:
            _raise(
                "ORCHESTRA_LAYOUT_GIT_ERROR",
                repository,
                f"new project state is ignored: {probe.relative_to(repository)}",
            )
        if ignored.returncode not in {1, 128}:
            _raise(
                "ORCHESTRA_LAYOUT_GIT_ERROR",
                repository,
                ignored.stderr.strip() or "cannot verify Git ignore state",
            )


def require_project_layout(repository: Path) -> Path:
    repository = _git_root(Path(repository))
    state, managed = _layout_state(repository)
    if state == "current":
        return repository / ".orchestra"
    detail = f"layout state={state}; managed={managed or 'none'}"
    code = {
        "missing": "ORCHESTRA_LAYOUT_MISSING",
        "partial": "ORCHESTRA_LAYOUT_PARTIAL",
        "old": "ORCHESTRA_LAYOUT_MISSING",
    }[state]
    _raise(code, repository, detail)


def migrate_project_layout(
    repository: Path,
    *,
    repair: bool = False,
    live_session_ids: frozenset[str] | None = None,
    _lock: bool = True,
    _allow_dirty: bool = False,
) -> dict[str, Any]:
    repository = _git_root(Path(repository))
    lock = repo_mutation_lock(repository) if _lock else nullcontext()
    with lock:
        state, managed = _layout_state(repository)
        if state == "current":
            raw_status, dirty_paths = _status(repository)
            if not raw_status or _allow_dirty:
                return {
                    "status": "already_current",
                    "repository": str(repository),
                    "managed_paths": managed,
                    "ownership": _isolated_session_ownership(repository, live_session_ids),
                    "repair_command": _repair_command(repository),
                }
            if not _layout_file_is_staged_new(repository):
                _raise(
                    "ORCHESTRA_LAYOUT_DIRTY",
                    repository,
                    f"current layout working tree is dirty: {dirty_paths[:5]}",
                )
            if not repair:
                _raise(
                    "ORCHESTRA_LAYOUT_PARTIAL",
                    repository,
                    "layout files are staged but the migration commit is missing",
                )
        if state == "missing":
            _raise("ORCHESTRA_LAYOUT_MISSING", repository, "no old or new project state exists")
        if state == "partial" and not repair:
            _raise(
                "ORCHESTRA_LAYOUT_PARTIAL",
                repository,
                f"old/new project state is mixed; managed={managed or 'none'}",
            )

        raw_status, dirty_paths = _status(repository)
        state_without_journal, managed_without_journal = _layout_state(
            repository, ignore_journal=True
        )
        if (
            repair
            and state == "partial"
            and state_without_journal == "current"
            and _journal_is_only_change(repository, dirty_paths)
        ):
            (repository / JOURNAL_FILE).unlink()
            return {
                "status": "repaired",
                "repository": str(repository),
                "managed_paths": managed_without_journal,
                "commit": _run(repository, "rev-parse", "HEAD").stdout.strip(),
                "ownership": _isolated_session_ownership(repository, live_session_ids),
                "repair_command": _repair_command(repository),
            }
        if raw_status and not _allow_dirty and (
            not repair or not _repair_dirty_is_allowed(dirty_paths)
        ):
            _raise(
                "ORCHESTRA_LAYOUT_DIRTY",
                repository,
                f"working tree is dirty: {dirty_paths[:5]}",
            )

        managed = sorted(
            name
            for name, (source, target) in OLD_TO_NEW.items()
            if (repository / source).exists() or (repository / target).exists()
        )
        if not managed:
            _raise("ORCHESTRA_LAYOUT_MISSING", repository, "no managed project paths exist")

        duplicate = [
            name
            for name in managed
            if (repository / OLD_TO_NEW[name][0]).exists()
            and (repository / OLD_TO_NEW[name][1]).exists()
        ]
        if duplicate:
            _raise(
                "ORCHESTRA_LAYOUT_PARTIAL",
                repository,
                f"both old and new paths exist: {duplicate}; automatic merge is unsafe",
                "Manually move non-conflicting entries from the old paths into .orchestra/, "
                "resolve same-name conflicts, remove empty old directories, then rerun --repair",
            )

        try:
            orchestra_root = repository / ".orchestra"
            orchestra_root.mkdir(parents=True, exist_ok=True)
            journal = {
                "schema_version": 1,
                "source_head": _run(repository, "rev-parse", "HEAD").stdout.strip(),
                "moves": {
                    OLD_TO_NEW[name][0].as_posix(): OLD_TO_NEW[name][1].as_posix()
                    for name in managed
                },
            }
            (repository / JOURNAL_FILE).write_text(_canonical_json(journal), encoding="utf-8")

            for name in managed:
                source, target = OLD_TO_NEW[name]
                source_path = repository / source
                target_path = repository / target
                if target_path.exists():
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                tracked = _run(repository, "ls-files", "-z", "--", source.as_posix()).stdout
                if tracked:
                    _run(repository, "mv", source.as_posix(), target.as_posix())
                else:
                    shutil.move(str(source_path), str(target_path))

            _ensure_not_ignored(repository, managed)
            layout = {
                "schema_version": 1,
                "layout": ".orchestra",
                "managed_paths": managed,
            }
            (repository / LAYOUT_FILE).write_text(_canonical_json(layout), encoding="utf-8")
            migration_candidates = [
                ".gitignore",
                LAYOUT_FILE.as_posix(),
                *(
                    path.as_posix()
                    for name in managed
                    for path in OLD_TO_NEW[name]
                ),
            ]
            migration_paths = [
                path
                for path in migration_candidates
                if path != ".orchestra/tasks"
                and (
                    (repository / path).exists()
                    or bool(_run(repository, "ls-files", "--", path).stdout)
                )
            ]
            _run(repository, "add", "-A", "--", *migration_paths)
            _run(repository, "reset", "-q", "--", JOURNAL_FILE.as_posix())

            observed, observed_managed = _layout_state(repository, ignore_journal=True)
            if observed != "current" or observed_managed != managed:
                _raise(
                    "ORCHESTRA_LAYOUT_GIT_ERROR",
                    repository,
                    f"post-move layout is {observed}: {observed_managed}",
                )
            _run(
                repository,
                "-c", "user.name=Orchestra",
                "-c", "user.email=orchestra@localhost",
                "commit", "-qm", "Orchestra: migrate project state to .orchestra",
            )
            (repository / JOURNAL_FILE).unlink(missing_ok=True)
            if _status(repository)[0] and not _allow_dirty:
                _raise("ORCHESTRA_LAYOUT_GIT_ERROR", repository, "migration commit is not clean")
            commit = _run(repository, "rev-parse", "HEAD").stdout.strip()
            return {
                "status": "repaired" if repair else "migrated",
                "repository": str(repository),
                "managed_paths": managed,
                "commit": commit,
                # The paths just moved; ownership pointing at the old ones is now wrong.
                "ownership": _isolated_session_ownership(repository, live_session_ids),
                "repair_command": _repair_command(repository),
            }
        except LayoutMigrationError:
            raise
        except Exception as exc:
            _raise("ORCHESTRA_LAYOUT_GIT_ERROR", repository, str(exc))


def migrate_worker_worktree(worktree: Path) -> dict[str, Any] | None:
    """Bring a worker's old-layout worktree to the layout its base checkout already has.

    A branch created before its project's migration keeps `docs/*` after the base
    checkout moved on (V-634: 22 such worktrees on one machine). Only a clean linked
    worktree over a current base is migrated, with the same commit as the base got.
    A dirty tree is refused, never stashed: the preserve path has lost work before
    (V-625, V-629). An old base is left to the V-611 error, which names the base.
    Returns None when there is nothing for this function to do.
    """
    worktree = Path(worktree).expanduser().resolve()
    top = _run(worktree, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != worktree:
        return None
    base = _base_checkout(worktree)
    if base == worktree or _layout_state(worktree)[0] != "old":
        return None
    if _layout_state(base)[0] != "current":
        return None
    raw_status, dirty_paths = _status(worktree)
    if raw_status:
        quoted = shlex.quote(str(worktree))
        script = Path(__file__).resolve().parents[1] / "scripts" / "migrate_orchestra_layout.py"
        raise LayoutMigrationError(
            "ORCHESTRA_LAYOUT_DIRTY",
            worktree,
            f"worker worktree {worktree} is in the old layout and has uncommitted "
            f"changes {dirty_paths[:5]}; it is migrated only when clean",
            repair_command=(
                f"git -C {quoted} add -A && git -C {quoted} commit -m "
                f"'WIP before layout migration' && "
                f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {quoted}"
            ),
        )
    result = migrate_project_layout(worktree)
    logger.info("migrated worker worktree %s to .orchestra: %s", worktree, result.get("commit"))
    return result


def migrate_project_layout_preserving_dirty(
    repository: Path, live_session_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Migrate one checkout while restoring its staged, unstaged and untracked work."""
    repository = _git_root(Path(repository))
    with repo_mutation_lock(repository):
        preserve_journal = _preserve_journal_path(repository)
        if preserve_journal.exists():
            value = json.loads(preserve_journal.read_text(encoding="utf-8"))
            recovered = _recover_preserved_dirty(repository, preserve_journal, value)
            if recovered is not None:
                return recovered

        state, _ = _layout_state(repository)
        if state == "current":
            return migrate_project_layout(
                repository,
                repair=False,
                _lock=False,
                _allow_dirty=True,
                live_session_ids=live_session_ids,
            )

        before_records = _status_records(repository)
        if not before_records:
            state, _ = _layout_state(repository)
            return migrate_project_layout(
                repository, repair=state == "partial", _lock=False,
                live_session_ids=live_session_ids,
            )
        _, managed_before = _layout_state(repository)
        unmerged = _run(
            repository, "diff", "--name-only", "--diff-filter=U", check=False
        ).stdout.splitlines()
        if unmerged:
            _raise(
                "ORCHESTRA_LAYOUT_DIRTY",
                repository,
                f"unmerged paths cannot be preserved automatically: {unmerged[:5]}",
            )

        source_head = _run(repository, "rev-parse", "HEAD").stdout.strip()
        status_before = _run(repository, "status", "--short").stdout.splitlines()
        transaction_id = uuid.uuid4().hex
        stash_message = f"orchestra-layout-preserve:{transaction_id}"
        journal: dict[str, Any] = {
            "schema_version": 1,
            "phase": "before_stash",
            "source_head": source_head,
            "stash_message": stash_message,
            "stash_oid": "",
            "managed_paths": managed_before,
            "status_records": before_records,
            "status_short": status_before,
        }
        _write_preserve_journal(preserve_journal, journal)
        stash_oid = ""
        try:
            _run(repository, "stash", "push", "--include-untracked", "-m", stash_message)
            stash_oid = _stash_oid_for_message(repository, stash_message) or ""
            journal.update({"phase": "stashed", "stash_oid": stash_oid})
            _write_preserve_journal(preserve_journal, journal)
            residual = _status_records(repository)
            unexpected = [record for record in residual if record not in before_records]
            if unexpected:
                _raise(
                    "ORCHESTRA_LAYOUT_GIT_ERROR",
                    repository,
                    "stash left changes outside the preserve snapshot; "
                    f"stash={stash_oid} unexpected={unexpected[:5]}",
                )

            _ensure_managed_placeholders(repository, managed_before)
            state, _ = _layout_state(repository)
            result = migrate_project_layout(
                repository,
                repair=state == "partial",
                _lock=False,
                _allow_dirty=True,
                live_session_ids=live_session_ids,
            )
            journal.update({"phase": "migrated", "migration_commit": result.get("commit", "")})
            _write_preserve_journal(preserve_journal, journal)

            if stash_oid:
                _restore_preserved_stash(repository, source_head, stash_oid)
                index_tree = f"{stash_oid}^2"
                dirty_paths = set(_diff_paths(repository, source_head, index_tree))
                dirty_paths.update(_diff_paths(repository, index_tree, stash_oid))
                _verify_restored_stash(
                    repository,
                    stash_oid,
                    dirty_paths,
                    _untracked_stash_paths(repository, stash_oid),
                )
            expected_records = _mapped_status_records(before_records)
            observed_records = sorted(
                _status_records(repository),
                key=lambda item: (item["path"], item["xy"], item.get("original", "")),
            )
            status_after = _run(repository, "status", "--short").stdout.splitlines()
            if observed_records != expected_records:
                _raise(
                    "ORCHESTRA_LAYOUT_GIT_ERROR",
                    repository,
                    "dirty status changed while restoring preserved work; "
                    f"stash={stash_oid} expected={expected_records[:5]} "
                    f"observed={observed_records[:5]}",
                )
            if stash_oid:
                stash_ref = _stash_ref(repository, stash_oid)
                if stash_ref is None:
                    _raise(
                        "ORCHESTRA_LAYOUT_GIT_ERROR",
                        repository,
                        f"preserved stash disappeared before verification: {stash_oid}",
                    )
                _run(repository, "stash", "drop", "-q", stash_ref)
            preserve_journal.unlink()
            return {
                **result,
                "dirty_preserved": True,
                "dirty_status_before": status_before,
                "dirty_status_after": status_after,
            }
        except Exception:
            if not stash_oid:
                stash_oid = _stash_oid_for_message(repository, stash_message) or ""
            if stash_oid:
                journal.update({"phase": "stashed", "stash_oid": stash_oid})
                _recover_preserved_dirty(repository, preserve_journal, journal)
            raise


def migrate_registered_projects(
    project_roots: Mapping[str, Path],
    *,
    preserve_dirty: bool = False,
    live_session_ids: frozenset[str] | None = None,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for project_id, repository in sorted(project_roots.items()):
        # The catalog is shared between machines, so tm_projects also carries the other
        # machine's scopes (V-634: nine VPS paths on the laptop). A checkout that is not
        # on this disk has nothing to migrate; logging it as a layout failure on every
        # start buried the real failures among them.
        if not Path(repository).expanduser().exists():
            results[str(project_id)] = {"status": "absent", "repository": str(repository)}
            continue
        try:
            if preserve_dirty:
                result = migrate_project_layout_preserving_dirty(
                    Path(repository), live_session_ids
                )
            else:
                result = migrate_project_layout(
                    Path(repository), repair=False, live_session_ids=live_session_ids,
                )
            results[str(project_id)] = result
            # Optional ignore metadata: a refusal there must not fail the migration.
            private_folder.ensure_main_private(repository)
        except LayoutMigrationError as exc:
            results[str(project_id)] = {
                "status": "failed",
                "code": exc.code,
                "repository": str(exc.repository),
                "error": str(exc),
                "repair_command": exc.repair_command,
            }
        except Exception as exc:
            # A checkout Orchestra does not own (corrupt object, permissions, an
            # sqlite lock) must degrade to one failed project, never to a boot loop.
            broken = Path(repository).expanduser()
            results[str(project_id)] = {
                "status": "failed",
                "code": "ORCHESTRA_LAYOUT_GIT_ERROR",
                "repository": str(broken),
                "error": f"{type(exc).__name__}: {exc}",
                "repair_command": _repair_command(broken),
            }
    return results


def _registered_project_roots() -> dict[str, Path]:
    from app.db import _conn

    with _conn() as connection:
        rows = connection.execute(
            "SELECT id,scope FROM tm_projects WHERE scope IS NOT NULL AND trim(scope)!='' "
            "ORDER BY id"
        ).fetchall()
    return {str(row["id"]): Path(str(row["scope"])) for row in rows}


def migrate_registered_project_layouts() -> dict[str, dict[str, Any]]:
    """Force-migrate every canonical tm_projects.scope; failures stay per-project.

    The only caller is `app/main.py` lifespan, which runs BEFORE `auto_resume_all()`:
    no session object exists yet, so every ownership repair here is durable.
    """
    return migrate_registered_projects(
        _registered_project_roots(), preserve_dirty=True,
        live_session_ids=frozenset(),
    )


def repair_registered_ownership(
    project_roots: Mapping[str, Path] | None = None, *, apply: bool = True,
    live_session_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """One-shot ownership repair across projects; a second run changes nothing.

    Layout migration runs per checkout, but the 13 rows it left behind span five
    projects, so the repair defaults to every registered `tm_projects.scope`.
    """
    roots = _registered_project_roots() if project_roots is None else dict(project_roots)
    projects: dict[str, dict[str, Any]] = {}
    for project_id, repository in sorted(roots.items()):
        projects[str(project_id)] = migrate_session_ownership(
            Path(repository), apply=apply, live_session_ids=live_session_ids,
        )
    return {
        "status": "ok",
        "applied": bool(apply),
        "changed": sum(result["changed"] for result in projects.values()),
        "attention_count": sum(result["attention_count"] for result in projects.values()),
        "deferred_count": sum(result["deferred_count"] for result in projects.values()),
        "projects": projects,
    }
