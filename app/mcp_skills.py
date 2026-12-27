"""Filesystem catalog for Orchestra MCP skills."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import stat
import subprocess
import time
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib import import_module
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
            previous, fd = fd, child
            os.close(previous)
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


class SkillPreloadError(ValueError):
    """A trusted skill contains an invalid or failed context preload."""


# Only fixed, built-in read-only commands. Status/diff may run repository-defined
# filters or external helpers; Python scripts in the project cwd are executable
# project content, not a trusted command. Neither is admitted here.
_GIT = ("/usr/bin/git", "--no-pager", "-c", "core.fsmonitor=false")
_PRELOAD_COMMANDS = {
    ("git", "rev-parse", "--short", "HEAD"): (*_GIT, "rev-parse", "--short", "HEAD"),
    ("git", "branch", "--show-current"): (*_GIT, "branch", "--show-current"),
}
_PRELOAD_ENV = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
}
_FENCE = re.compile(r"(?P<prefix>(?:[ \t]*(?:>|(?:[-+*]|[0-9]+[.)])[ \t]+))*[ \t]*)(?P<marker>`{3,}|~{3,})(?P<tail>.*)")
_DIRECTIVE = re.compile(r" {0,3}!`([^`\r\n]+)`(?:[ \t]+(\|\|[ \t]+true))?[ \t]*")
_SUPPRESS = re.compile(r"[ \t]+\|\|[ \t]+true[ \t]*$")
_TRUNCATED = "\n[skill preload stdout truncated]"


def _is_trusted_preload_path(skill_path: Path, trusted_roots: Iterable[Path]) -> bool:
    # No symlink components, even when an alias resolves into a trusted root.
    # The catalog already opens skill content descriptor-relative; repeat the
    # same path validation for callers of the standalone rendering helper.
    path = Path(skill_path).absolute()
    try:
        if path.resolve(strict=True) != path or ".." in path.parts:
            return False
        for candidate in trusted_roots:
            root = Path(candidate).absolute()
            if not path.is_relative_to(root) or path == root:
                continue
            with _open_directory(root.parts[1:]) as fd:
                with _open_skill(fd, path.relative_to(root)):
                    return True
    except (OSError, RuntimeError, ValueError):
        return False
    return False


def _preload_directives(lines: list[str]) -> Iterator[tuple[int, tuple[str, ...], bool]]:
    fence: tuple[str, int, str, int] | None = None
    inline = 0
    frontmatter = bool(lines and lines[0].strip() == "---")
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if frontmatter:
            if index and body.strip() == "---":
                frontmatter = False
            continue
        match = _FENCE.fullmatch(body)
        if match:
            marker, prefix, tail = match["marker"], match["prefix"], match["tail"]
            container = re.sub(r"[ \t]", "", prefix)
            indent = len(prefix.expandtabs(4))
            if fence is not None:
                char, length, opening_container, opening_indent = fence
                same_container = container == opening_container
                indent_limit = max(3, opening_indent) if not opening_container else opening_indent
                # A list's opening marker is not repeated on its closing
                # fence: the continuation is indented to the content column.
                list_continuation = (
                    opening_container.strip(">") and container == ">" * opening_container.count(">")
                    and opening_indent <= indent <= opening_indent + 3
                )
                if (marker[0] == char and len(marker) >= length and not tail.strip()
                        and ((same_container and indent <= indent_limit) or list_continuation)):
                    fence = None
                continue
            fence = (marker[0], len(marker), container, indent)
            # Preserve a preceding unmatched inline delimiter. A fence-like
            # line inside multiline inline code must not reset that guard.
            continue
        if fence is not None:
            continue
        directive = _DIRECTIVE.fullmatch(body) if not inline else None
        if directive:
            command, outside = directive.groups()
            inside = _SUPPRESS.search(command)
            if inside and outside:
                raise SkillPreloadError(f"Duplicate exit suppression on line {index + 1}")
            if inside:
                command = command[:inside.start()]
            argv = _PRELOAD_COMMANDS.get(tuple(command.split()))
            if argv is None:
                raise SkillPreloadError(f"Preload command not allowlisted on line {index + 1}")
            yield index, argv, bool(inside or outside)
            continue
        # Indented code is never a directive. Track multiline inline code spans
        # conservatively, including unmatched delimiters.
        if body.startswith(("    ", "\t")) and not inline:
            continue
        for tick in re.finditer(r"`+", body):
            length = len(tick.group())
            if inline == length:
                inline = 0
            elif not inline:
                preceding = body[:tick.start()]
                escapes = len(preceding) - len(preceding.rstrip("\\"))
                if escapes % 2 == 0:
                    inline = length


def _mask_preload_output(text: str) -> str:
    try:
        secret_mask = import_module(".secret_mask", __package__)
    except ModuleNotFoundError as exc:
        # Partial worker bundles may not contain the masking module at all.
        # Do not silently fall back if an installed module fails to import.
        if exc.name != f"{__package__}.secret_mask":
            raise
        return text
    for name in ("mask_secrets", "mask_text"):
        mask = getattr(secret_mask, name, None)
        if callable(mask):
            return mask(text)
    raise SkillPreloadError("Skill preload secret masker unavailable")


def _run_preload(argv: tuple[str, ...], *, cwd: Path | str | None, timeout: float,
                 stdout_cap: int, suppress_exit: bool) -> str:
    deadline = time.monotonic() + timeout
    output = bytearray()
    truncated = False
    try:
        with subprocess.Popen(argv, cwd=cwd, env=_PRELOAD_ENV, shell=False,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise subprocess.TimeoutExpired(argv, timeout)
                        chunk = os.read(proc.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        room = stdout_cap - len(output)
                        output.extend(chunk[:room])
                        truncated |= len(chunk) > room
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                # Abort the whole process group on timeout or interrupted read,
                # including a descendant that still holds stdout open.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
    except subprocess.TimeoutExpired as exc:
        raise SkillPreloadError("Skill preload timed out") from exc
    except OSError as exc:
        raise SkillPreloadError("Could not execute skill preload") from exc
    if code and not suppress_exit:
        raise SkillPreloadError(f"Skill preload failed (exit {code})")
    if truncated:
        # A clipped token might no longer match the secret masker's patterns.
        # Keep only complete lines when the capture budget was exhausted.
        del output[output.rfind(b"\n") + 1:]
    text = _mask_preload_output(output.decode("utf-8", errors="ignore"))
    # The marker is metadata outside the captured stdout budget.
    encoded = text.encode("utf-8")
    truncated |= len(encoded) > stdout_cap
    text = encoded[:stdout_cap].decode("utf-8", errors="ignore")
    text = text.rstrip("\r\n")
    if truncated:
        text += _TRUNCATED if text else _TRUNCATED.lstrip("\n")
    return text


def render_trusted_skill_preloads(
    text: str, *, skill_path: Path, trusted_roots: Iterable[Path],
    cwd: Path | str | None = None, timeout: float = 1.0, stdout_cap: int = 4096,
) -> str:
    """Render standalone directives only in explicitly trusted skill content.

    Untrusted paths return the original text. Output is never parsed again as
    directives. Timeout and stdout cap apply to each admitted command.
    """
    if not _is_trusted_preload_path(skill_path, trusted_roots):
        return text
    if not (0 < timeout < float("inf")) or stdout_cap < 0:
        raise ValueError("Invalid skill preload limits")
    # Markdown line endings are CR/LF, not all Unicode splitlines separators.
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", text)
    # Validate the entire document before executing any command.
    for index, argv, suppress in list(_preload_directives(lines)):
        ending = lines[index][len(lines[index].rstrip("\r\n")):]
        lines[index] = _run_preload(argv, cwd=cwd, timeout=timeout,
                                    stdout_cap=stdout_cap, suppress_exit=suppress) + ending
    return "".join(lines)


def get(scope: str, name: str, *, execute_preload: bool = False) -> Skill:
    if not _NAME.fullmatch(name):
        raise ValueError("Skill names must contain 1–64 lowercase letters, digits, underscores or hyphens and start with a letter or digit")
    with closing(_catalog(scope, fetch=name)) as catalog:
        skill = next(catalog, None)
    if skill is None:
        raise LookupError(f"Unknown skill: {name}")
    # Scope overrides (including aliases into the pipeline) are not trusted.
    # Home skill roots are user content, not Orchestra-owned system skills.
    if execute_preload and skill.source == "pipeline":
        skill = replace(skill, text=render_trusted_skill_preloads(
            skill.text, skill_path=skill.path, trusted_roots=(_PIPELINE_SKILLS,),
            cwd=scope or None,
        ))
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
