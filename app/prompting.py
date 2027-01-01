"""Prompt composition — pure file/template helpers for agent prompts."""

import hashlib
import logging
import os
import re
import shutil
import subprocess
import tomllib
import uuid
from dataclasses import dataclass
from functools import lru_cache
from itertools import zip_longest
from pathlib import Path

from app.workspace import _exclude_worktree_artifacts, tracked_paths
from app.private_folder import has_worker_memory_project_state as _has_worker_memory_project_state

logger = logging.getLogger(__name__)

# Single source of prompts = .orchestra/pipelines/default/prompts/ (app/prompts/ removed —
# no legacy fallback). These helpers feed dashboard prompt view, role icons,
# skill injection, and the template hash — all off the default pipeline.
_PROMPTS_DIR = Path(__file__).parent.parent / ".orchestra" / "pipelines" / "default" / "prompts"
_MODULES_DIR = _PROMPTS_DIR / "modules"
_SKILLS_DIR = _PROMPTS_DIR / "skills"
_REPO_ROOT = _PROMPTS_DIR.parents[3]

_ORCHESTRATOR_ROLES = frozenset({"orchestrator", "sub-orchestrator"})
_IDENTITY_PLACEHOLDERS = re.compile(r"\{(worker_name|orchestrator_name|scope|branch)\}")
_WORKER_MEMORY_BLOCK = re.compile(r"\n*<worker-memory>.*?</worker-memory>", re.DOTALL)
WORKER_MEMORY_L1_BUDGET_CHARS = 4000

# Saved prompts can also mention these tags in ordinary prose.
_INDEX_BLOCK_RE = re.compile(
    r"\n*(^<worker-templates-index>\n.*?\n</worker-templates-index>(?=\n|$))",
    re.DOTALL | re.MULTILINE,
)


def strip_index_block(prompt: str) -> str:
    return _INDEX_BLOCK_RE.sub("", prompt or "")


@lru_cache(maxsize=32)
def _worker_memory_overview(path: str, source: str, fingerprint: str, budget: int) -> str:
    """Deterministic L0/L1, keyed by source content, never a stale writable sidecar.

    This is an extractive index, not a claim that a heuristic summarized every rule.
    Full lines and headings retain their original line addresses in L2.
    """
    lines = source.splitlines()
    headings = [(i + 1, line) for i, line in enumerate(lines) if re.match(r"^#{1,2}\s+", line)]
    header = (f"L0 worker memory | {len(source)} chars, {len(lines)} lines\n"
              f"L2: {path}\nSHA-256: {fingerprint}\n"
              "Read relevant L2 line ranges from disk before relying on omitted details.\n"
              "L1 section index (inclusive lines):\n")
    index = []
    for pos, (start, title) in enumerate(headings):
        # A top-level heading owns its complete subtree.
        level = len(title) - len(title.lstrip('#'))
        end = next((n - 1 for n, following in headings[pos + 1:]
                    if len(following) - len(following.lstrip('#')) <= level), len(lines))
        index.append(f"{start}-{end} {title}")
    # Prioritize active rules, then recent working facts. No model call, timestamp or
    # mutable sidecar enters the prefix. An exceptionally large TOC is explicitly partial.
    rule = re.compile(r"must|never|required|active|rule|важно|нельзя|обяз|правил|актив", re.I)
    candidates = [(i + 1, line) for i, line in enumerate(lines)
                  if line.strip() and not line.startswith('#')]
    selected = []
    selected_chars = 0
    used = set()
    text = header
    for entry in index:
        if len(text) + len(entry) + 100 > budget:
            text += "[Index exceeds budget; remaining headings are in L2.]\n"
            break
        text += entry + '\n'
    text += "L1 extracted rules / recent facts (not exhaustive):\n"
    rules = reversed([item for item in candidates if rule.search(item[1])])
    # Reserve attention for both active rules and the latest facts, even when
    # older rules alone could fill the complete budget.
    priority = (item for pair in zip_longest(rules, reversed(candidates)) for item in pair if item)
    for number, line in priority:
        if number in used:
            continue
        used.add(number)
        entry = f"L{number}: {line}"
        if len(text) + selected_chars + len(entry) + 1 <= budget:
            selected.append((number, entry))
            selected_chars += len(entry) + 1
    return (text + '\n'.join(entry for _, entry in sorted(selected)))[:budget]


@dataclass(frozen=True)
class SkillInjectionResult:
    written: int
    requested: int
    home_path: str
    home_path_is_file: bool = False
    home_path_tracked: bool = False
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class CodexProjectDocPreflight:
    path: str
    actual_bytes: int | None
    budget_bytes: int | None
    first_truncated_line: int | None
    instruction: str = ""
    diagnostic: str = ""


def is_orchestrator_role(role: str) -> bool:
    return role in _ORCHESTRATOR_ROLES


@lru_cache(maxsize=1)
def _retired_skill_hashes() -> dict[str, frozenset[str]]:
    """Return hashes of canonical skill files removed from this repository."""
    prefix = ".orchestra/pipelines/default/prompts/skills/"
    pathspec = prefix + "*.md"
    removed_paths: set[str] = set()
    history = subprocess.run(
        [
            "git", "-C", str(_REPO_ROOT), "log", "--all", "--no-renames",
            "--diff-filter=D", "--format=", "--name-only", "--",
            pathspec,
        ],
        capture_output=True,
        text=True,
    )
    if history.returncode == 0:
        for line in history.stdout.splitlines():
            if not line.startswith(prefix) or Path(line).parent.as_posix() != prefix.rstrip("/"):
                continue
            name = Path(line).stem
            if not (_SKILLS_DIR / f"{name}.md").exists():
                removed_paths.add(line)

    working = subprocess.run(
        [
            "git", "-C", str(_REPO_ROOT), "diff", "HEAD", "--no-renames", "--name-only",
            "--diff-filter=D", "--", pathspec,
        ],
        capture_output=True,
        text=True,
    )
    if working.returncode == 0:
        for line in working.stdout.splitlines():
            if not line.startswith(prefix) or Path(line).parent.as_posix() != prefix.rstrip("/"):
                continue
            name = Path(line).stem
            if (_SKILLS_DIR / f"{name}.md").exists():
                continue
            removed_paths.add(line)

    removed: dict[str, set[str]] = {}
    for path in sorted(removed_paths):
        name = Path(path).stem
        history = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "log", "--all", "--follow", "--format=%H", "--name-only", "--", path],
            capture_output=True,
            text=True,
        )
        if history.returncode != 0:
            continue
        revision = None
        for line in history.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            if re.fullmatch(r"[0-9a-f]{40,64}", line):
                revision = line
                continue
            if revision is None:
                continue
            prior = subprocess.run(
                ["git", "-C", str(_REPO_ROOT), "show", f"{revision}:{line}"],
                capture_output=True,
            )
            if prior.returncode == 0:
                removed.setdefault(name, set()).add(
                    hashlib.sha256(prior.stdout).hexdigest()
                )
    return {name: frozenset(digests) for name, digests in removed.items()}


def _copy_skill_file(source: Path, destination: Path) -> bool:
    created = _run_as_agent(["mkdir", "-p", str(destination.parent)], capture_output=True)
    if created.returncode != 0:
        return False
    tmp = destination.parent / f".SKILL.md.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        copied = _run_as_agent(["cp", "-p", str(source), str(tmp)], capture_output=True)
        if copied.returncode != 0:
            return False
        moved = _run_as_agent(["mv", "-f", str(tmp), str(destination)], capture_output=True)
        return moved.returncode == 0
    finally:
        if tmp.exists():
            _run_as_agent(["rm", "-f", str(tmp)], capture_output=True)


def safe_format_prompt(template: str, **kwargs: str) -> str:
    """Substitute only known identity placeholders, leaving other {braces} intact."""
    return _IDENTITY_PLACEHOLDERS.sub(lambda m: kwargs.get(m.group(1), m.group(0)), template)


def _nested_kb_scope(scope: str, primary: Path) -> bool:
    """Check only the supplied routing scope. Its layout never supplies worker memory."""
    from app.orchestra_layout import JOURNAL_FILE, LAYOUT_FILE, _has_legacy_layout_roots, _layout_state

    if not scope:
        return False
    parent = Path(scope)
    if not parent.is_absolute() or parent not in primary.parents:
        return False
    marker = parent / LAYOUT_FILE
    try:
        if parent.resolve(strict=True) != parent:
            return False
        if (parent / ".git").exists() or (parent / ".git").is_symlink():
            return False
        if marker.parent.is_symlink() or marker.is_symlink() or not marker.is_file():
            return False
        return (
            not _has_legacy_layout_roots(parent)
            and not (parent / JOURNAL_FILE).is_symlink()
            and _layout_state(parent)[0] == "current"
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def _nested_kb_without_memory(scope: str, cwd: str, worktree: Path, primary: Path) -> bool:
    """Prove a prepared or resumed session owns a KB-only nested source worktree."""
    from app.orchestra_layout import _has_legacy_layout_roots
    from app.workspace import validate_repo_root

    if Path(cwd) != worktree or primary == worktree or not _nested_kb_scope(scope, primary):
        return False
    try:
        if worktree.resolve(strict=True) != worktree:
            return False
        if _has_worker_memory_project_state(primary) or _has_legacy_layout_roots(worktree):
            return False
        state = worktree / ".orchestra"
        if state.is_symlink() or not state.is_dir():
            return False
        if any(
            entry.name not in {"kb", "private", "tasks"} or entry.is_symlink() or not entry.is_dir()
            for entry in state.iterdir()
        ):
            return False
        # Inspect the directory boundary and Git index only, never KB or private contents.
        return (
            (state / "kb").is_dir()
            and validate_repo_root(str(worktree)) == primary
            and bool(tracked_paths(worktree, [".orchestra/kb"]))
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # A failed identity or metadata probe is not evidence of absence.
        return False


def load_worker_memory(
    name: str,
    role: str,
    scope: str,
    repository_path: str = "",
    allow_absent_project: bool = False,
    allow_missing_layout: bool = False,
    _resume_cwd: str = "",
) -> str:
    """Load persistent memory from .orchestra/workers/{name}.md or {role}.md.

    Agents keep concise personal observations here; the file survives kill/respawn/compact
    and is re-read whenever the prompt is (re)assembled. A worker can belong to a
    repository below its parent's scope, so its repository checkout takes precedence.
    """
    base = Path(repository_path or scope)
    from app.orchestra_layout import LayoutMigrationError, has_effective_layout, migrate_worker_worktree

    has_layout = has_effective_layout(base)
    if not has_layout and repository_path:
        # Resume, auto-switch and the first message all assemble the prompt here, so this
        # is the one place a worker branch left behind by its base's migration catches up.
        try:
            migrate_worker_worktree(base)
        except LayoutMigrationError as error:
            if not allow_missing_layout:
                raise
            logger.warning(
                "worker memory skipped for %s: project layout is unavailable (%s)",
                base, error,
            )
        has_layout = has_effective_layout(base)
    if not has_layout:
        if not allow_missing_layout:
            if allow_absent_project:
                from app.orchestra_layout import _base_checkout

                # A linked branch can contain task outputs over a source-only base.
                # The general source-only rule requires both checkouts to lack managed state.
                primary = _base_checkout(base)
                if not any(_has_worker_memory_project_state(root) for root in (base, primary)):
                    return ""
                # Only a prepared or resumed session supplies its actual cwd.
                # A scope and repository path alone cannot opt into this case.
                if _resume_cwd and repository_path and _nested_kb_without_memory(
                    scope, _resume_cwd, base, primary,
                ):
                    logger.info("Skipping unavailable personal memory for nested worktree %s", base)
                    return ""
            raise LayoutMigrationError(
                "ORCHESTRA_LAYOUT_MISSING", base, ".orchestra/layout.json is missing"
            )
        logger.info(
            "worker memory skipped for %s: .orchestra/layout.json is missing",
            base,
        )
        return ""
    for filename in (f"{name}.md", f"{role}.md" if role else None):
        if not filename:
            continue
        path = base / ".orchestra" / "workers" / filename
        if path.is_file():
            try:
                raw = path.read_bytes()
                source = raw.decode('utf-8')
                content = source.strip()
                if content:
                    logger.info(f"Loaded worker memory: {path} ({len(content)} chars)")
                    if len(content) <= WORKER_MEMORY_L1_BUDGET_CHARS:
                        return content
                    return _worker_memory_overview(
                        str(path), source, hashlib.sha256(raw).hexdigest(), WORKER_MEMORY_L1_BUDGET_CHARS,
                    )
            except Exception as e:
                logger.warning(f"Failed to read worker memory {path}: {e}")
    return ""


def refresh_worker_memory(
    prompt: str,
    name: str,
    role: str,
    scope: str,
    repository_path: str = "",
    *,
    allow_absent_project: bool = False,
    allow_missing_layout: bool = False,
    _resume_cwd: str = "",
) -> str:
    """Re-read personal memory from disk and swap it into an already-assembled prompt.

    The prompt is assembled once (spawn / _load_from_db) but re-injected on every
    resume and compact, so without this the agent keeps receiving the memory as it
    was at the last server restart — measured in #137 as 11 of 13 live sessions
    carrying a stale block, the worst missing 61% of its own file.
    """
    prompt_without_memory = strip_worker_memory(prompt)
    mem = load_worker_memory(
        name,
        role,
        scope,
        repository_path,
        allow_absent_project,
        allow_missing_layout,
        _resume_cwd,
    )
    block = f"<worker-memory>\n{mem}\n</worker-memory>" if mem else ""
    return f"{prompt_without_memory}\n\n{block}" if block else prompt_without_memory


def strip_worker_memory(prompt: str) -> str:
    """Remove every persisted memory block while preserving all other prompt bytes."""
    return _WORKER_MEMORY_BLOCK.sub("", prompt)


def read_prompt(name: str) -> str:
    p = _PROMPTS_DIR / name
    return p.read_text() if p.exists() else ""


def parse_role_frontmatter(text: str) -> tuple[dict, str]:
    """Parse YAML frontmatter from role .md file. Returns (meta, body)."""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    try:
        import yaml
        meta = yaml.safe_load(parts[1]) or {}
    except Exception:
        meta = {}
    body = parts[2].strip()
    return meta, body


def _load_modules(module_names: list[str]) -> str:
    parts = []
    for name in module_names:
        p = _MODULES_DIR / f"{name}.md"
        if p.exists():
            parts.append(p.read_text().strip())
        else:
            logger.warning(f"Module '{name}' not found at {p}")
    return "\n\n".join(parts)


def role_prompt_file(role: str, pipeline_name: str = "default") -> str:
    """Find the best prompt for a role. Parses frontmatter, returns body + modules.
    Falls back to 'worker' role if role file not found."""
    fallback_role = "orchestrator" if is_orchestrator_role(role) else "worker"
    for prompt_role in dict.fromkeys((role, fallback_role)):
        role_path = _PROMPTS_DIR / "roles" / f"{prompt_role}.md"
        if role_path.exists():
            meta, body = parse_role_frontmatter(role_path.read_text(encoding="utf-8"))
            if body:
                modules = meta.get("modules", []) or []
                if not modules:
                    try:
                        from app.pipeline import load_pipeline, resolve_role

                        manifest = load_pipeline(pipeline_name)
                        if prompt_role in manifest.roles:
                            modules = list(resolve_role(manifest, prompt_role).modules)
                    except Exception:
                        modules = []
                if modules:
                    body = body + "\n\n" + _load_modules(modules)
                return body
    return ""


def get_role_icons() -> dict[str, str]:
    """Role icons from the manifest (`roles.<name>.tg.emoji`) of the default pipeline.

    Role .md bodies are frontmatter-free, so the old `icon:` read returned {} on every
    call. `scripts/extract-manifest.py` maps frontmatter `icon` → `tg.emoji`, so the
    manifest is where that field lives now — and `load_pipeline` is cached, unlike the
    per-request directory scan this replaced.
    """
    from app.pipeline import DEFAULT_PIPELINE, load_pipeline

    cfg = load_pipeline(DEFAULT_PIPELINE)
    return {name: spec.tg.emoji for name, spec in cfg.roles.items() if spec.tg and spec.tg.emoji}


def prompt_template_hash(role_or_orch) -> str:
    """Hash only the static template files (base.md + role.md + role modules).
    Accepts role string or legacy bool (is_orchestrator)."""
    if isinstance(role_or_orch, bool):
        role = "orchestrator" if role_or_orch else "worker"
    else:
        role = role_or_orch
    content = read_prompt("base.md") + role_prompt_file(role)
    return hashlib.md5(content.encode()).hexdigest()[:8]


def _run_as_agent(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run command as agent user if ORCHESTRA_AGENT_UID set (cap_drop=ALL workaround)."""
    agent_uid = os.environ.get("ORCHESTRA_AGENT_UID")
    if agent_uid:
        gosu = shutil.which("gosu")
        if gosu:
            args = [gosu, agent_uid] + args
    return subprocess.run(args, **kwargs)


def inject_skills_to_worktree_report(
    skill_names: list[str], worktree_path: str, home_dir: str = ".claude",
) -> SkillInjectionResult:
    """Copy resolved pipeline skills, references and scripts into the CLI skill directory.

    Runs on every backend (re)connect, not just at worktree creation — a long-lived agent
    would otherwise keep the skill files from the day it was spawned, and a skill added to a
    role after spawn would never reach anyone. Same reasoning, same seam as `sync_agents_md`.

    ``home_dir`` is the only thing that differs between runtimes: Claude discovers skills in
    `.claude/skills/`, Codex in `.codex/skills/` (verified on codex-cli 0.145.0 — a project
    directory is searched upward from cwd alongside `$CODEX_HOME/skills` and `~/.agents/skills`,
    and the three sources are merged, not replaced). One mechanism, two addresses: a second
    copy of this function would be two places for the guards below to drift apart.

    ``worktree_path`` is the agent's worktree when it has one, otherwise its plain cwd —
    orchestrators run without a worktree, so a worktree-only path never delivered to them.
    That cwd is a REAL repository the user works in by hand, hence the two guards below.

    A repo that TRACKS `<home_dir>/skills/<name>/SKILL.md` owns that file: `info/exclude` cannot
    ignore a tracked path, so overwriting it leaves the tree dirty forever and blocks
    every merge. Such skills are left alone — the agent reads the repo's own version, which
    the CLI already loads from the same path.

    Returns enough evidence for the session to distinguish a safe no-op from a
    repo-owned home-file conflict. The public int wrapper below remains stable.
    """
    home = Path(worktree_path) / home_dir
    if not _SKILLS_DIR.is_dir():
        return SkillInjectionResult(
            written=0, requested=len(skill_names), home_path=str(home),
            skipped=("missing_skill_root",),
        )
    wt = Path(worktree_path)
    rels = {sname: f"{home_dir}/skills/{sname}/SKILL.md" for sname in skill_names}
    resource_sources = {}
    for sname in skill_names:
        source_dir = _SKILLS_DIR / sname
        resources = {}
        for folder in ("references", "scripts"):
            root = source_dir / folder
            if source_dir.is_symlink() or root.is_symlink():
                continue
            for source in sorted(root.rglob("*")):
                if not source.is_file() or source.is_symlink():
                    continue
                if any(parent.is_symlink() for parent in source.parents
                       if parent.is_relative_to(root)):
                    continue
                rel = f"{home_dir}/skills/{sname}/{source.relative_to(source_dir)}"
                resources[source] = rel
        resource_sources[sname] = resources
    current_sources = {path.stem for path in _SKILLS_DIR.glob("*.md")}
    retired_names = set(_retired_skill_hashes()) - current_sources - set(skill_names)
    retired_rels = {
        name: f"{home_dir}/skills/{name}/SKILL.md" for name in retired_names
    }
    retired_tmp_rels = {
        name: f"{home_dir}/skills/{name}/.SKILL.md.*.tmp" for name in retired_names
    }
    try:
        tracked = tracked_paths(
            wt,
            [home_dir, *rels.values(), *(rel for resources in resource_sources.values() for rel in resources.values()),
             *retired_rels.values(), *retired_tmp_rels.values()],
        )
    except RuntimeError as exc:
        # Git failing (not a repo, ownership, broken worktree) proves nothing about who owns
        # these files. Writing on a guess is what dirties someone else's repository.
        logger.warning(f"{exc} — skill injection skipped for {wt}")
        return SkillInjectionResult(
            written=0, requested=len(skill_names), home_path=str(home),
            skipped=("unsafe_git_state",),
        )
    if home.exists() and not home.is_dir():
        # Measured on a live repo: `Aperant` tracks a read-only zero-byte FILE named `.codex`.
        # `mkdir -p` then fails once per skill per connect. The repo owns that name — bail out
        # quietly rather than log the same failure five times forever or clobber their file.
        logger.info(f"'{home}' exists and is not a directory — skill injection skipped")
        return SkillInjectionResult(
            written=0, requested=len(skill_names), home_path=str(home),
            home_path_is_file=True, home_path_tracked=home_dir in tracked,
            skipped=("home_path_is_file",),
        )
    skills_home = home / "skills"
    if home.is_symlink() or skills_home.is_symlink():
        return SkillInjectionResult(
            written=0, requested=len(skill_names), home_path=str(home),
            skipped=("symlink_skill_home",),
        )
    if not home.is_symlink() and not skills_home.is_symlink():
        for name, rel in retired_rels.items():
            dest = wt / rel
            skill_dir = dest.parent
            if skill_dir.is_symlink():
                continue
            if rel not in tracked and not dest.is_symlink() and dest.is_file():
                try:
                    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
                except OSError:
                    digest = ""
                if digest in _retired_skill_hashes()[name]:
                    try:
                        dest.unlink()
                    except OSError as exc:
                        logger.warning(f"Retired managed skill at {dest} could not be removed ({exc})")
            for temp in skill_dir.glob(".SKILL.md.*.tmp"):
                temp_rel = temp.relative_to(wt).as_posix()
                if (temp_rel in tracked or temp.is_symlink() or not temp.is_file()
                        or not re.fullmatch(r"\.SKILL\.md\.\d+\.[0-9a-f]{8}\.tmp", temp.name)):
                    continue
                try:
                    temp.unlink()
                except OSError as exc:
                    logger.warning(f"Retired skill write temp at {temp} could not be removed ({exc})")
            try:
                skill_dir.rmdir()
            except OSError:
                pass
            else:
                logger.info(f"Removed retired managed skill directory at {skill_dir}")
    if not skill_names:
        return SkillInjectionResult(
            written=0, requested=0, home_path=str(home), skipped=("no_skills",),
        )
    injected = 0
    wrote_files = False
    skipped: list[str] = []
    for sname in skill_names:
        skill_src = _SKILLS_DIR / f"{sname}.md"
        if not skill_src.exists():
            logger.warning(f"Skill '{sname}' not found in {_SKILLS_DIR}")
            skipped.append(f"missing_source:{sname}")
            continue
        if rels[sname] in tracked:
            logger.info(f"Skill '{sname}' is tracked by the repo at {wt} — injection skipped")
            skipped.append(f"tracked_skill:{sname}")
            continue
        skill_dir = wt / home_dir / "skills" / sname
        if skill_dir.is_symlink():
            logger.warning(f"Skill directory at {skill_dir} is a symlink — skipped")
            skipped.append(f"symlink_skill_dir:{sname}")
            continue
        dest = skill_dir / "SKILL.md"
        if dest.is_symlink():
            logger.warning(f"Skill '{sname}' at {dest} is a symlink — skipped (copy would clobber its target)")
            skipped.append(f"symlink:{sname}")
            continue
        unchanged = False
        try:
            unchanged = dest.is_file() and dest.read_bytes() == skill_src.read_bytes()
        except OSError as exc:
            logger.warning(f"Skill '{sname}' at {dest} unreadable ({exc}) — rewriting")
        if not unchanged:
            if not _copy_skill_file(skill_src, dest):
                logger.warning(f"Skill '{sname}' install failed at {dest}")
                skipped.append(f"install_failed:{sname}")
                continue
            injected += 1
            wrote_files = True
        for source, rel in resource_sources[sname].items():
            resource_dest = wt / rel
            folder = resource_dest.relative_to(skill_dir).parts[0]
            if any(parent.is_symlink() for parent in resource_dest.parents
                   if parent.is_relative_to(skill_dir)):
                skipped.append(f"symlink_{folder}:{sname}")
                continue
            if (rel in tracked or resource_dest.is_symlink()
                    or (resource_dest.exists() and not resource_dest.is_file())):
                continue
            try:
                if (resource_dest.is_file()
                        and resource_dest.read_bytes() == source.read_bytes()
                        and (resource_dest.stat().st_mode & 0o111) == (source.stat().st_mode & 0o111)):
                    continue
            except OSError:
                pass
            if _copy_skill_file(source, resource_dest):
                wrote_files = True
            else:
                logger.warning(f"Skill {folder} install failed at {resource_dest}")
                skipped.append(f"install_failed_{folder.rstrip('s')}:{sname}")
    if wrote_files:
        # Only after actually planting something, and only the directory we wrote — this path
        # may be the user's working repository, where adding unrelated ignore rules is a side
        # effect we have no mandate for. Without this, a repo that ignores neither `.claude/`
        # nor `.codex/` (games and seedon ignore neither) gets permanent untracked junk in the
        # user's `git status`.
        try:
            _exclude_worktree_artifacts(wt, only=(f"{home_dir}/",))
        except Exception as exc:
            logger.warning(f"could not exclude {home_dir}/ in {wt}: {exc}")
        # Path is logged, not just the count: whether a CLI actually discovers this directory
        # is not something we detect (see ORCHESTRA_CODEX_SKILL_INDEX). If an agent turns out
        # to have no skills, this line is the evidence of where they were put.
        logger.info(
            f"Refreshed {injected} skill entrypoints into {worktree_path}/{home_dir}/skills/"
        )
    return SkillInjectionResult(
        written=injected, requested=len(skill_names), home_path=str(home),
        skipped=tuple(skipped),
    )


def inject_skills_to_worktree(
    skill_names: list[str], worktree_path: str, home_dir: str = ".claude",
) -> int:
    """Backward-compatible count-only wrapper over the diagnostic injector."""
    return inject_skills_to_worktree_report(
        skill_names, worktree_path, home_dir,
    ).written


def codex_project_doc_preflight(
    worktree_path: str,
    *,
    codex_home: str | None = None,
) -> CodexProjectDocPreflight:
    """Diagnose a provably truncated root AGENTS.md without changing it or config."""
    doc = Path(worktree_path) / "AGENTS.md"
    read_doc = doc
    if doc.is_symlink():
        try:
            root = Path(worktree_path).resolve(strict=True)
            resolved = doc.resolve(strict=True)
            resolved.relative_to(root)
            if not resolved.is_file():
                raise ValueError("not a regular file")
            read_doc = resolved
        except (OSError, RuntimeError, ValueError):
            return CodexProjectDocPreflight(
                str(doc), None, None, None,
                diagnostic=f"Codex project-doc preflight skipped unsafe symlink: {doc}",
            )
    if not read_doc.exists() or not read_doc.is_file():
        return CodexProjectDocPreflight(str(doc), None, None, None)
    config_root = Path(
        codex_home
        or os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
    ).expanduser()
    config = config_root / "config.toml"
    try:
        parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return CodexProjectDocPreflight(str(doc), None, None, None)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        return CodexProjectDocPreflight(
            str(doc), None, None, None,
            diagnostic=(
                f"Codex project-doc budget unavailable: {config}: "
                f"{type(exc).__name__}: {exc}"
            ),
        )
    budget = parsed.get("project_doc_max_bytes")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        return CodexProjectDocPreflight(str(doc), None, None, None)
    try:
        content = read_doc.read_bytes()
    except OSError as exc:
        return CodexProjectDocPreflight(
            str(doc), None, budget, None,
            diagnostic=f"Codex project-doc unreadable: {doc}: {type(exc).__name__}: {exc}",
        )
    actual = len(content)
    if actual <= budget:
        return CodexProjectDocPreflight(str(doc), actual, budget, None)
    offset = 0
    first_truncated_line = 1
    for line_number, line in enumerate(content.splitlines(keepends=True), 1):
        if offset + len(line) > budget:
            first_truncated_line = line_number
            break
        offset += len(line)
    diagnostic = (
        f"Codex project doc exceeds configured auto-load budget: {doc} is "
        f"{actual} bytes, project_doc_max_bytes={budget}; first line not fully "
        f"inside the budget is line {first_truncated_line}."
    )
    instruction = (
        "[Orchestra project-doc warning: Codex auto-load is incomplete. "
        f"{doc} is {actual} bytes with configured budget {budget}. "
        "Keep task context bounded: consult only task-relevant sections on demand. "
        "Maintainer action: slim AGENTS.md and move detailed guidance into .orchestra/kb/ "
        "with a descriptive index entry. Do not bulk-read the truncated tail.]"
    )
    return CodexProjectDocPreflight(
        str(doc), actual, budget, first_truncated_line,
        instruction=instruction, diagnostic=diagnostic,
    )


_SKILL_INDEX_HEADER = """## Available skills (progressive loading)

The entries below are an index, not loaded instructions. When a request matches a skill description, you MUST read that skill file completely before acting. Do not read unrelated skill files. Skills apply only to the current request."""


def _read_skill_index_entry(path: Path) -> tuple[str, str, Path]:
    text = path.read_text(encoding="utf-8")
    meta, _ = parse_role_frontmatter(text)
    name = meta.get("name") if isinstance(meta, dict) else None
    description = meta.get("description") if isinstance(meta, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError("missing frontmatter name")
    if "\n" in name or "\r" in name:
        raise ValueError("frontmatter name must be one line")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("missing frontmatter description")
    return name.strip(), " ".join(description.split()), path.resolve()


def build_skills_index(
    required_skill_files: list[Path],
    optional_skill_files: list[Path],
) -> str:
    """Generate a progressive skill catalog from canonical source files.

    Required files are explicit pipeline role configuration and fail backend
    construction on any read/frontmatter error. Optional project files are ambient:
    malformed entries are logged and omitted.
    """
    entries: list[str] = []
    seen: set[str] = set()
    for required, paths in (
        (True, required_skill_files),
        (False, optional_skill_files),
    ):
        for path in paths:
            try:
                name, description, resolved = _read_skill_index_entry(Path(path))
            except (OSError, UnicodeError, ValueError) as exc:
                if required:
                    logger.error("Required skill '%s' is invalid: %s", path, exc)
                    raise ValueError(f"required skill '{path}' is invalid: {exc}") from exc
                logger.warning("Skipping optional skill '%s': %s", path, exc)
                continue
            if name in seen:
                continue
            seen.add(name)
            entries.append(f"- `{name}` — {description} — `{resolved}`")
    if not entries:
        return ""
    return _SKILL_INDEX_HEADER + "\n\n" + "\n".join(entries)


def _project_skill_files(worktree_path: str) -> list[Path]:
    """Return project skills whose live files still match committed HEAD."""
    try:
        worktree = Path(worktree_path).resolve()
        skills_candidate = worktree / ".claude" / "skills"
        if skills_candidate.is_symlink():
            logger.warning("Project skill root is a symlink: %s", skills_candidate)
            return []
        skills_root = skills_candidate.resolve()
    except (OSError, RuntimeError) as exc:
        logger.warning("Project skill root cannot be resolved in %s: %s", worktree_path, exc)
        return []
    if not skills_root.is_relative_to(worktree):
        logger.warning("Project skill root escapes worktree: %s", skills_root)
        return []
    try:
        tracked = subprocess.run(
            ["git", "ls-files", "-z", "--", ".claude/skills/*/SKILL.md"],
            cwd=worktree,
            capture_output=True,
        )
    except OSError as exc:
        logger.warning("Project skill discovery failed in %s: %s", worktree, exc)
        return []
    if tracked.returncode != 0:
        logger.debug("No Git project skills in %s", worktree)
        return []
    try:
        relative_paths = tracked.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError as exc:
        logger.warning("Project skill paths are not UTF-8 in %s: %s", worktree, exc)
        return []

    result: list[Path] = []
    for relative in sorted(path for path in relative_paths if path):
        candidate = worktree / relative
        if candidate.is_symlink():
            logger.warning("Skipping project skill symlink: %s", candidate)
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            logger.warning("Skipping missing project skill '%s': %s", candidate, exc)
            continue
        if not resolved.is_relative_to(skills_root) or not resolved.is_file():
            logger.warning("Skipping project skill outside canonical root: %s", resolved)
            continue
        try:
            clean = subprocess.run(
                ["git", "diff", "--quiet", "HEAD", "--", relative],
                cwd=worktree,
                capture_output=True,
            )
        except OSError as exc:
            logger.warning("Skipping project skill '%s': diff failed: %s", candidate, exc)
            continue
        if clean.returncode != 0:
            detail = (
                "diff failed"
                if clean.returncode > 1
                else "working file differs from committed HEAD"
            )
            logger.warning("Skipping project skill '%s': %s", candidate, detail)
            continue
        result.append(resolved)
    return result


def build_codex_skills_index(
    pipeline_name: str,
    skill_names: list[str] | str,
    worktree_path: str,
) -> str:
    """Build the live skill index for a Codex backend.

    Pipeline files are explicit/required. Project discovery is added separately
    below; keeping the resolver here ensures both sources share one output format.
    """
    from app.pipeline import PIPELINES_DIR, _is_safe_component

    # Empty pipeline (legacy sessions, ad-hoc workers) → no pipeline skills.
    # Project discovery below still runs. Don't fail the whole send.
    if not pipeline_name:
        pipeline_name = "default"
    if not _is_safe_component(pipeline_name):
        raise ValueError(f"unsafe pipeline name '{pipeline_name}'")
    pipelines_root = PIPELINES_DIR.resolve()
    skills_candidate = pipelines_root / pipeline_name / "prompts" / "skills"
    if skills_candidate.is_symlink():
        raise ValueError(f"unsafe pipeline skill root symlink '{skills_candidate}'")
    skills_root = skills_candidate.resolve()
    if not skills_root.is_relative_to(pipelines_root):
        raise ValueError(f"unsafe pipeline skill root '{skills_root}'")

    required: list[Path] = []
    if skill_names == "all":
        for candidate in sorted(skills_root.glob("*.md")):
            if candidate.is_symlink():
                raise ValueError(f"unsafe pipeline skill path (symlink): '{candidate}'")
            path = candidate.resolve()
            if not path.is_relative_to(skills_root):
                raise ValueError(f"unsafe pipeline skill path '{path}'")
            required.append(path)
    else:
        for name in skill_names:
            if not _is_safe_component(name):
                raise ValueError(f"unsafe skill name '{name}'")
            candidate = skills_root / f"{name}.md"
            if candidate.is_symlink():
                raise ValueError(f"unsafe pipeline skill path (symlink): '{candidate}'")
            path = candidate.resolve()
            if not path.is_relative_to(skills_root):
                raise ValueError(f"unsafe pipeline skill path '{path}'")
            required.append(path)

    return build_skills_index(required, _project_skill_files(worktree_path))



def build_overlay_prompt_block(
    scope: str = "",
    *,
    role: str = "",
    is_orchestrator: bool | None = None,
    allow_overlay_context: bool = False,
) -> str:
    """Assemble validated overlay Markdown snippets (global -> scoped project) with bounded size.

    Enforces public-core coding worker isolation via ``app.overlay.overlay_prompt_snippets``.
    """
    from app.overlay import MAX_OVERLAY_PROMPT_CHARS, overlay_prompt_snippets

    sections = overlay_prompt_snippets(
        scope,
        role=role,
        is_orchestrator=is_orchestrator,
        allow_overlay_context=allow_overlay_context,
    )
    if not sections:
        return ""

    open_tag = "<overlay-context>\n"
    close_tag = "\n</overlay-context>"
    budget = MAX_OVERLAY_PROMPT_CHARS - len(open_tag) - len(close_tag)
    chunks: list[str] = []
    used = 0
    truncated = False

    for heading, snippets in sections:
        section_header = f"## {heading}\n"
        header_emitted = False
        for snippet in snippets:
            entry = f"### {snippet.name}\n{snippet.text}"
            prefix = ("\n\n" if chunks else "") + ("" if header_emitted else section_header + "\n")
            needed = len(prefix) + len(entry)
            if used + needed > budget:
                remaining = budget - used - len(prefix)
                notice = "\n[... overlay context truncated to prompt budget ...]"
                if remaining > len(notice) + 32:
                    clipped = entry[: remaining - len(notice)].rstrip() + notice
                    chunks.append(prefix + clipped)
                elif not truncated:
                    if budget <= 0:
                        chunks.clear()
                    elif budget < len(notice):
                        chunks[:] = [notice[:budget]]
                    else:
                        body = "".join(chunks)
                        max_body = budget - len(notice)
                        if len(body) > max_body:
                            body = body[:max_body].rstrip()
                        chunks[:] = [body + notice] if body else [notice]
                truncated = True
                break
            chunks.append(prefix + entry)
            used += needed
            header_emitted = True
        if truncated:
            logger.warning(
                "Overlay prompt block truncated at %d chars for role=%s scope=%s",
                MAX_OVERLAY_PROMPT_CHARS,
                role,
                scope,
            )
            break

    if not chunks:
        return ""
    return f"{open_tag}{''.join(chunks)}{close_tag}"


def skillcache_hints(scope: str, session_id: str, role: str, runtime: str, disabled_tools) -> str:
    """List the exact active intents granted to this role and runtime."""
    if (runtime not in {"claude", "codex", "antigravity"} or role in {"reader", "reviewer"}
            or "capsule_run" in disabled_tools or not os.environ.get("ORCHESTRA_SKILLCACHE_CONFIG", "").strip()):
        return ""
    from app.skillcache import service
    from app.skillcache.pilots import MANIFESTS
    from app.skillcache.usage import record_invocation

    try:
        config = service.settings()
        access = service.access(config, principal=f"orchestra:{session_id}", scope=scope,
                                invocation="hint", origin="orchestra")
        if not access:
            return ""
        registry = service.registry(config)
        entries = []
        for skill in sorted(access.skills):
            intent = MANIFESTS[skill]["intent"]
            row = registry.lookup(scope, skill, intent)
            if row:
                entries.append(f"- `{skill}` / `{intent}` — {MANIFESTS[skill]['description']}")
        if entries:
            record_invocation("hints", "emit", origin="hints")
            return ("## SkillCache\nUse capsule_run only when the request matches an exact read-only intent. "
                    "For unavailable capsules, follow the original skill.\n" + "\n".join(entries))
    except Exception as exc:
        logger.warning("SkillCache hints unavailable (%s)", type(exc).__name__)
    return ""
