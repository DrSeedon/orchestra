"""Filesystem catalog for Orchestra MCP skills."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_DELIMITER = re.compile(rb"---[ \t]*(?:\r?\n)?")
_MAX_FRONTMATTER = 64 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_PIPELINE_SKILLS = Path(__file__).resolve().parents[1] / ".orchestra/pipelines/default/prompts/skills"
SKILL_USAGE_LOG_ENV = "ORCHESTRA_SKILL_USAGE_LOG"
SKILL_PAPERCUTS_LOG_ENV = "ORCHESTRA_SKILL_PAPERCUTS_LOG"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    source: str
    path: Path
    text: str

    def summary(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description, "source": self.source}

    def files(self) -> list[dict[str, str]]:
        if self.path.name == "SKILL.md":
            directory = self.path.parent
        else:
            # Flat pipeline entrypoints keep their sidecars in a sibling directory.
            directory = self.path.with_suffix("")
        files = []
        try:
            with _open_directory(directory.parts[1:]) as skill_fd:
                for folder in ("references", "scripts"):
                    files.extend(
                        {"relative_path": path.as_posix(), "absolute_path": str(directory / path)}
                        for path in _regular_files(skill_fd, Path(folder))
                    )
        except OSError:
            pass
        return files


@contextmanager
def _open_directory(parts: tuple[str, ...], parent_fd: int | None = None) -> Iterator[int]:
    """Walk one component at a time without following any symlink."""
    fd = os.open("/", _DIR_FLAGS) if parent_fd is None else os.dup(parent_fd)
    try:
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _regular_files(parent_fd: int, relative: Path) -> Iterator[Path]:
    try:
        with _open_directory((relative.name,), parent_fd) as fd:
            for name in sorted(os.listdir(fd)):
                try:
                    mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                except OSError:
                    continue
                path = relative / name
                if stat.S_ISDIR(mode):
                    yield from _regular_files(fd, path)
                elif stat.S_ISREG(mode):
                    yield path
    except OSError:
        return


def _roots(scope: str) -> Iterator[tuple[Path, str, bool]]:
    if scope:
        for relative in (".claude/skills", ".agents/skills"):
            yield Path(os.path.abspath(scope)) / relative, f"scope/{relative}", False
    yield _PIPELINE_SKILLS, "pipeline", True
    for relative in (".claude/skills", ".codex/skills"):
        yield Path.home() / relative, f"~/{relative}", False


def _skill_target(path: Path, roots: dict[Path, tuple[int, bool]]) -> tuple[Path, int, Path] | None:
    # Resolution is only a locator for approved aliases. No file is read through
    # either the alias or the resulting absolute path.
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    for root, (fd, allow_flat) in roots.items():
        if not resolved.is_relative_to(root):
            continue
        relative = resolved.relative_to(root)
        parts = relative.parts
        if len(parts) == 2 and parts[1] == "SKILL.md" and _NAME.fullmatch(parts[0]):
            return resolved, fd, relative
        if allow_flat and len(parts) == 1 and relative.suffix == ".md" and _NAME.fullmatch(relative.stem):
            return resolved, fd, relative
    return None


@contextmanager
def _open_skill(root_fd: int, relative: Path) -> Iterator[BinaryIO]:
    with _open_directory(relative.parent.parts, root_fd) as parent_fd:
        fd = os.open(relative.name, _FILE_FLAGS, dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("Skill must be a regular file")
            yield stream


def _frontmatter(stream: BinaryIO) -> bytes | None:
    if not _DELIMITER.fullmatch(stream.readline(_MAX_FRONTMATTER)):
        return None
    header = bytearray()
    while len(header) < _MAX_FRONTMATTER:
        line = stream.readline(_MAX_FRONTMATTER - len(header))
        if not line:
            break
        if _DELIMITER.fullmatch(line):
            return bytes(header)
        header.extend(line)
    raise ValueError("Incomplete or oversized skill frontmatter")


def _catalog(scope: str, *, fetch: str | None = None) -> Iterator[Skill]:
    import yaml

    seen: set[str] = set()
    with ExitStack() as stack:
        sources = []
        roots = {}
        for path, source, allow_flat in _roots(scope):
            try:
                fd = stack.enter_context(_open_directory(path.parts[1:]))
            except OSError:
                continue
            roots[path] = (fd, allow_flat)
            sources.append((path, source, allow_flat, fd))

        for root, source, allow_flat, fd in sources:
            for entry in sorted(os.listdir(fd)):
                flat = allow_flat and entry.endswith(".md")
                default_name = Path(entry).stem if flat else entry
                if not _NAME.fullmatch(default_name):
                    continue
                path = root / entry if flat else root / entry / "SKILL.md"
                target = _skill_target(path, roots)
                if target is None:
                    continue
                resolved, root_fd, relative = target
                try:
                    with _open_skill(root_fd, relative) as stream:
                        header = _frontmatter(stream)
                        if (flat or resolved.name != "SKILL.md") and header is None:
                            continue
                        metadata = yaml.safe_load(header) if header else {}
                        if not isinstance(metadata, dict):
                            continue
                        name = metadata.get("name", default_name)
                        if (not isinstance(name, str) or not _NAME.fullmatch(name)
                                or name in seen or (fetch is not None and name != fetch)):
                            continue
                        text = ""
                        if fetch is not None:
                            stream.seek(0)
                            text = stream.read().decode().replace("\r\n", "\n").replace("\r", "\n")
                except (OSError, ValueError, yaml.YAMLError):
                    continue
                description = metadata.get("description")
                description = " ".join(description.split()) if isinstance(description, str) else ""
                seen.add(name)
                yield Skill(name, description, source, resolved, text)


def search(scope: str, query: str = "") -> list[dict[str, str]]:
    terms = query.casefold().split()
    return [skill.summary() for skill in _catalog(scope)
            if all(term in f"{skill.name} {skill.description}".casefold() for term in terms)]


def get(scope: str, name: str) -> Skill:
    if not _NAME.fullmatch(name):
        raise ValueError("Skill names must contain 1–64 lowercase letters, digits, underscores or hyphens and start with a letter or digit")
    with closing(_catalog(scope, fetch=name)) as catalog:
        skill = next(catalog, None)
    if skill is None:
        raise LookupError(f"Unknown skill: {name}")
    return skill


def record_usage(name: str, *, worker: str, role: str, session_id: str, scope: str) -> None:
    try:
        override = os.environ.get(SKILL_USAGE_LOG_ENV)
        path = Path(override) if override else Path.home() / ".claude/skill-usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        event = {"ts": datetime.now(timezone.utc).isoformat(), "skill": name,
                 "provider": "orchestra-mcp", "worker": worker, "role": role,
                 "session_id": session_id, "scope": scope}
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode()
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


def _papercuts_log_path() -> Path:
    override = os.environ.get(SKILL_PAPERCUTS_LOG_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude/skill-papercuts.jsonl"


def record_papercut(
    skill: str,
    *,
    tried: str,
    expected: str,
    actual: str,
    suggested_fix: str = "",
    worker: str = "",
    role: str = "",
    session_id: str = "",
    scope: str = "",
) -> dict[str, str]:
    clean = (skill or "").strip().lower()
    if not _NAME.fullmatch(clean):
        raise ValueError(f"Invalid skill name: {skill!r}")
    for key, val in (("tried", tried), ("expected", expected), ("actual", actual)):
        if not (val or "").strip():
            raise ValueError(f"{key} must not be empty")
    entry = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "skill": clean,
        "tried": tried.strip()[:500],
        "expected": expected.strip()[:500],
        "actual": actual.strip()[:500],
        "suggested_fix": (suggested_fix or "").strip()[:500],
        "provider": "orchestra_mcp",
        "worker": worker,
        "role": role,
        "session_id": session_id,
        "scope": scope,
    }
    try:
        path = _papercuts_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return entry
