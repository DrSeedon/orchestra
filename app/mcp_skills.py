"""Filesystem catalog for Orchestra MCP skills."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
_PIPELINE_SKILLS = Path(__file__).resolve().parents[1] / ".orchestra/pipelines/default/prompts/skills"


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
        if self.path.name != "SKILL.md":
            return []
        directory = self.path.parent
        files = []
        for folder in ("references", "scripts"):
            root = _contained_path(directory / folder, directory)
            if root is None or not root.is_dir():
                continue
            for path in sorted(root.rglob("*")):
                resolved = _contained_path(path, root)
                if resolved is not None and resolved.is_file():
                    relative = Path(folder) / path.relative_to(root)
                    files.append({"relative_path": relative.as_posix(), "absolute_path": str(resolved)})
        return files


def _contained_path(path: Path, root: Path) -> Path | None:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_relative_to(root) else None


def _roots(scope: str) -> Iterator[tuple[Path, str, bool]]:
    if scope and Path(scope).is_dir():
        scope_root = Path(scope).resolve()
        for relative in (".claude/skills", ".agents/skills"):
            root = _contained_path(scope_root / relative, scope_root)
            if root is not None:
                yield root, f"scope/{relative}", False
    yield _PIPELINE_SKILLS, "pipeline", True
    for relative in (".claude/skills", ".codex/skills"):
        yield Path.home() / relative, f"~/{relative}", False


def _read_skill(path: Path, root: Path, source: str, default_name: str, flat: bool) -> Skill | None:
    # Parse only frontmatter with the repository's existing YAML dependency.
    import yaml

    resolved = _contained_path(path, root)
    if resolved is None or not resolved.is_file():
        return None
    try:
        text = resolved.read_text(encoding="utf-8")
        match = _FRONTMATTER.match(text)
        if flat and match is None:
            return None
        metadata = yaml.safe_load(match[1]) if match else {}
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if not isinstance(metadata, dict):
        return None
    name = metadata.get("name", default_name)
    description = metadata.get("description", "")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return None
    return Skill(name, " ".join(description.split()) if isinstance(description, str) else "", source, resolved, text)


def _catalog(scope: str) -> Iterator[Skill]:
    seen: set[str] = set()
    for path, source, allow_flat in _roots(scope):
        try:
            root = path.resolve()
            entries = sorted(root.iterdir())
        except (OSError, RuntimeError):
            continue
        for entry in entries:
            flat = allow_flat and entry.suffix == ".md"
            default_name = entry.stem if flat else entry.name
            if not _NAME.fullmatch(default_name):
                continue
            skill = _read_skill(entry if flat else entry / "SKILL.md", root, source, default_name, flat)
            if skill is not None and skill.name not in seen:
                seen.add(skill.name)
                yield skill


def search(scope: str, query: str = "") -> list[dict[str, str]]:
    terms = query.casefold().split()
    return [skill.summary() for skill in _catalog(scope)
            if all(term in f"{skill.name} {skill.description}".casefold() for term in terms)]


def get(scope: str, name: str) -> Skill:
    if not _NAME.fullmatch(name):
        raise ValueError("Skill names must contain 1–64 lowercase letters, digits, underscores or hyphens and start with a letter or digit")
    for skill in _catalog(scope):
        if skill.name == name:
            return skill
    raise LookupError(f"Unknown skill: {name}")


def record_usage(name: str, *, worker: str, role: str, session_id: str, scope: str) -> None:
    try:
        path = Path.home() / ".claude/hooks/skill-usage.jsonl"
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
