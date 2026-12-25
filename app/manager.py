"""SessionManager — registry, lifecycle, persistence for all agent sessions."""

import asyncio
import itertools
import json
import logging
import os
import re
import sqlite3
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.task_refs import task_ref as public_task_ref
from app.session import AgentSession, AgentStatus, PERSISTENT_PROMPT
from app.tool_scoping import parse_disabled_tools
from app.session_state import (
    ACTIVE_SESSION_STATUSES, TargetUnavailable, platform_interruption_notice, require_target,
)
from app.events import InjectedMessage, MessageProvenance
from app.kb_index import kb_index_block
from app import private_folder, temp_rules, worker_templates
from app.prompting import (
    is_orchestrator_role, safe_format_prompt,
    prompt_template_hash, inject_skills_to_worktree,
    refresh_worker_memory, strip_worker_memory,
)

# Matches "task-42/worker-name" or "PAR-42/worker-name" — extracts task number from branch
_TASK_BRANCH_RE = re.compile(r"^(?:task-)((?:V-)?\d+)/|^[A-Z]{2,5}-(\d+)/")

#: Deterministic spacing (seconds) between cold Antigravity restart notices in
#: `auto_resume_all()` so simultaneous Hub/local `agy` startups do not stampede
#: CPU/disk and trigger 60s `ACP setup request timed out`.
AUTO_RESUME_AGY_STAGGER_S = 2.5
from app.workspace import (
    create_worktree, discard_prepared_worktree, remove_worktree,
    parse_owned_dirs, bounded_git_env, WorktreeRemovalError,
    validate_repo_root, resolve_base_branch as resolve_git_base_branch,
    repo_root, preflight_worktree_layout, WorktreeLayoutConflict,
)
from app.models import (
    COMPAT_MODEL_SPECS, PersistentModeError, require_persistent_worker,
    CONTEXT_LIMITS,
    backend_for_model,
    execution_backend_for_model,
    cache_policy_for_runtime,
    ensure_dashboard_visible,
    ensure_spawn_allowed,
    ensure_hub_orchestrator_allowed,
    ensure_hub_worker_allowed, hub_worker_context,
    get_model_spec,
    resolve_model,
    runtime_for_record,
    scope_gate_kwargs, validate_effort_override, is_effort_override,
)
from app.pipeline import (
    DEFAULT_PIPELINE,
    build_system_prompt,
    get_active_pipeline,
    get_role,
    get_worktree_config,
    load_pipeline,
    resolve_effort,
    resolve_role,
    template_path,
    validate_spawn,
)
from app.db import (
    get_session, get_session_by_name, get_all_sessions, has_persistent_worker, publish_ready_session,
    archive_session, SessionArchiveConflict, get_stats, save_session, update_session_lifecycle,
    get_confirmed_runtime_handoff_attempt, get_latest_runtime_handoff_for_session,
    list_latest_runtime_handoffs,
    list_runtime_handoff_attempts, update_runtime_handoff_status,
)
from app.errtext import err_text
from app.tasks import spawn_supervised

logger = logging.getLogger(__name__)

_adhoc_serial = itertools.count(1)


def enc_cli_dir(cwd: str) -> str:
    """~/.claude/projects/<this> — path separators, dots, and underscores map to '-'.
    Case is preserved.

    The leading '-' (from the leading '/') is part of the name and must stay:
    stripping it produced a directory the CLI never reads. The CLI also maps
    dots and underscores in temporary paths to '-'. scripts/migrate_agent.py re-exports this
    function so the encoding cannot drift a second time.
    """
    return cwd.replace("/", "-").replace(".", "-").replace("_", "-")


# Клиент MCP отваливается по таймауту через 30 с (mcp_stdio.py). Ждём заведомо меньше,
# чтобы вызывающий получил внятный отказ, а не ReadTimeout, неотличимый от мёртвого сервера.
LOCK_WAIT_LIMIT_SECONDS = 25.0
async def _archive_hub_workspaces(
    worktree: str,
    name: str,
    *,
    required: bool = True,
    best_effort_remote_cleanup: bool = False,
) -> None:
    """Archive/cleanup Hub workspaces with best-effort tail tolerance after durable archival."""
    from app.backend_hub import archive_for_worktree

    try:
        archived = await archive_for_worktree(
            worktree,
            best_effort_remote_cleanup=best_effort_remote_cleanup,
        )
    except Exception as exc:
        if required:
            raise
        logger.warning("[%s] retained Hub archive pending (history kept): %s", name, exc)
        return
    if archived:
        logger.info("[%s] archived hub workspaces %s (local metadata retained; remote projects removed)", name, archived)



class LockBusy(RuntimeError):
    """Лок сессии занят дольше отведённого: у вызова есть кто уступить и кому повторить."""

    def __init__(self, what: str, worker: str, waited: float):
        self.what, self.worker, self.waited = what, worker, waited
        super().__init__(
            f"worker '{worker}' is busy: another operation has held the session lock for "
            f"{waited:.0f}s (message delivery or merge in flight). Nothing was changed — "
            f"retry {what} in ~30s."
        )


class SpawnConflict(ValueError):
    def __init__(self, message, code, next_action, worker=None):
        super().__init__(message)
        self.result = {"code": code, "next_action": next_action}
        if worker:
            self.result["existing_worker"] = {"name": worker["name"], "status": worker["status"]}


def _name_conflict(name, worker):
    return SpawnConflict(
        f"worker '{name}' already exists ({worker['status']}). Use send_message instead",
        "WORKER_NAME_IN_USE", {"code": "REUSE_WORKER", "tool": "send_message",
                               "arguments": {"to": name}}, worker,
    )


def _check_spawn_task_owner(identity, scope):
    from app.db import _conn
    with _conn() as conn:
        row = conn.execute(
            "SELECT t.worker_session_id, t.acceptance_command, s.name, s.status FROM tm_tasks t "
            "LEFT JOIN sessions s ON s.id=t.worker_session_id AND s.scope=? "
            "WHERE t.id=? AND t.project_id=?",
            (scope, identity["id"], identity["project_id"]),
        ).fetchone()
    if row and row["worker_session_id"] is not None:
        worker = row if row["name"] else None
        holder = f" to worker '{worker['name']}'" if worker else ""
        raise SpawnConflict(
            f"task #{identity['par_number']} is already assigned{holder}. Create a separate task",
            "TASK_ALREADY_ASSIGNED", {"code": "CREATE_NEW_TASK", "tool": "task_create"}, worker,
        )
    return row["acceptance_command"] if row else None


class LifecycleQuarantineError(RuntimeError):
    """A durable task/branch binding blocks delivery until an explicit repair."""

    def __init__(self, lifecycle: dict):
        self.lifecycle = lifecycle
        super().__init__(str(lifecycle["message"]))

    def envelope(self) -> dict:
        return {
            "code": self.lifecycle["code"],
            "message": self.lifecycle["message"],
            "retryable": False,
            "outcome_unknown": False,
            "details": {
                "task_id": self.lifecycle["task_id"],
                "repair": self.lifecycle["repair"],
            },
        }


@asynccontextmanager
async def wait_for_session_lock(lock, *, what: str, worker: str, limit: float | None = None):
    """Взять лок сессии так, чтобы ожидание было ВИДНО снаружи.

    Замер #27: доставка держит лок секундами (коннект CLI-бэкенда 1.6–2.0 с, а `connect()`
    внутри разрешает себе до 60 с), git при этом занимает 0.01 с. Раньше ожидание не
    оставляло ни строки в журнале и ни поля в ответе — снаружи оно было неотличимо от
    зависшего сервера.
    """
    # Предел читается в момент вызова, а не как значение по умолчанию: значение по умолчанию
    # вычисляется при определении функции, и подмена константы в тесте молча не сработала бы.
    limit = LOCK_WAIT_LIMIT_SECONDS if limit is None else limit
    started = time.monotonic()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=limit)
    except asyncio.TimeoutError:
        waited = time.monotonic() - started
        logger.warning("%s for %s gave up after %.1fs waiting for the session lock",
                       what, worker, waited)
        raise LockBusy(what, worker, waited) from None
    waited = time.monotonic() - started
    if waited > 0.5:
        logger.warning("%s for %s waited %.1fs for the session lock", what, worker, waited)
    try:
        yield waited
    finally:
        lock.release()


def next_adhoc_branch(worker_name: str) -> str:
    """Имя ветки для авто-переключения перед доставкой сообщения.

    Секунды эпохи БЕЗ усечения. Прежняя форма `str(int(time.time()))[-6:]` замыкала
    пространство имён каждые 10**6 с = 11.57 суток, а ветки `adhoc-*` не удаляются —
    столкновение было гарантировано временем, а не вероятностью, и приводило к тихому
    переселению воркера на чужую ветку 11-суточной давности (#27, E2).

    ВНИМАНИЕ, зависимость между слоями: порядковый номер живёт в ПРОЦЕССЕ и обнуляется
    рестартом, поэтому теоретически возможен повтор имени при рестарте внутри одной
    секунды. Это допустимо ТОЛЬКО потому, что второй слой — `expect_absent=True` в
    `switch_worktree_branch` — делает такой повтор громким отказом. Снимете второй слой
    как «лишнюю паранойю» — вернёте тихую порчу данных, а не просто упростите код.
    """
    return f"adhoc-{int(time.time())}-{next(_adhoc_serial)}/{worker_name}"

from app.runtime_env import MCP_BASE_ENV, MCP_STDIO_CMD  # noqa: F401 — re-exported for callers

COLOR_PALETTE = [
    "#818cf8", "#34d399", "#f97316", "#38bdf8", "#f472b6",
    "#a78bfa", "#fbbf24", "#2dd4bf", "#fb7185", "#4ade80",
    "#60a5fa", "#c084fc", "#facc15", "#22d3ee", "#fb923c",
    "#f87171", "#a3e635", "#e879f9", "#67e8f9", "#93c5fd",
    "#86efac", "#fca5a5", "#fde68a", "#5eead4",
]


async def _wait_owned_task(task: asyncio.Task) -> asyncio.CancelledError | None:
    """Wait without letting caller cancellation penetrate an owned operation."""
    cancellation = None
    current = asyncio.current_task()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if current is not None and current.cancelling():
                cancellation = cancellation or error
                while current.cancelling():
                    current.uncancel()
            elif task.done():
                break
            else:
                raise
        except BaseException:
            break
    return cancellation


def get_active_profile(scope: str = "", parent_profile: str = "") -> str:
    return parent_profile or ""


def _fmt_role_catalog_entry(rr) -> str:
    """Форматировать одну запись каталога ролей из :class:`ResolvedRole`.

    Совпадает по форме с ``_roles_catalog`` (заголовок ### `name` (label) — model,
    описание, when/not_for). Источник полей — манифест (ResolvedRole), не frontmatter.
    """
    desc = (rr.description or "").strip().replace("\n", " ")
    entry = f"### `{rr.name}` ({rr.label}) — model: {rr.model}"
    if desc:
        entry += f"\n{desc}"
    if rr.when:
        entry += f"\n- ✅ **When**: {rr.when.strip()}"
    if rr.not_for:
        entry += f"\n- ❌ **Not for**: {rr.not_for.strip()}"
    if "*" in rr.can_spawn:
        spawn = "any role"
    elif rr.can_spawn:
        spawn = ", ".join(f"`{r}`" for r in rr.can_spawn)
    else:
        spawn = "none (cannot spawn)"
    entry += f"\n- 🌱 **Can spawn**: {spawn}"
    skills = rr.skills
    if isinstance(skills, list) and skills:
        entry += f"\n- 🔧 **Skills**: {', '.join(skills)}"
    return entry


def _roles_catalog_from_manifest(pipeline: str, parent_role: str) -> str:
    """Каталог ролей оркестратору из манифеста, отфильтрованный по ``can_spawn``.

    B2: показываем ВСЕ роли из ``can_spawn`` родителя (включая под-оркестраторов).
    ``can_spawn=['*']`` → все роли пайплайна. Сортировка по ``order``. Закрывает
    дефект плоского ``_roles_catalog`` (показывал бы запретные роли).
    """
    cfg = load_pipeline(pipeline)
    parent = cfg.roles.get(parent_role)
    if parent is None:
        return ""
    if "*" in parent.can_spawn:
        # S1: wildcard НЕ включает саму роль-родителя (upstream _roles_catalog
        # пропускал orchestrator из своего же каталога воркеров).
        visible = [r for r in cfg.roles if r != parent_role]
    else:
        visible = list(parent.can_spawn)
    visible = [r for r in visible if r in cfg.roles]
    if not visible:
        return ""
    entries = [
        _fmt_role_catalog_entry(resolve_role(cfg, r))
        for r in sorted(visible, key=lambda r: cfg.roles[r].order)
    ]
    return ('## Available worker roles\nSpawn with `role="<name>"`. '
            'If no role specified, defaults to `worker`.\n\n' + "\n\n".join(entries))


def ROLE_SYSTEM_PROMPT(
    pipeline: str,
    role: str,
    scope: str = "",
    *,
    allow_overlay_context: bool = False,
) -> str:
    """Системный промпт роли из файлов: слои, индекс KB и статический каталог ролей.

    Единственный источник — ``.orchestra/pipelines/<pipeline>/prompts/`` через
    :func:`build_system_prompt`. Для оркестратора добавляется каталог ролей
    (фильтр ``can_spawn``). Живое состояние доступно через инструменты и API,
    поэтому изменения БД не переписывают кешируемый префикс.

    Оглавление базы знаний ``scope`` идёт ЗДЕСЬ, а не в файлах ролей: список тем
    принадлежит проекту агента, а не пайплайну, и обязан обновляться без рестарта —
    эта функция зовётся и при спавне, и при переинжекте (:meth:`assemble_prompt`).
    Блока нет ни в одном ``prompts/modules/*.md``, поэтому роль с коротким списком
    ``modules`` (reducer) не может его потерять — на этом #490 терял вынесенные блоки.

    Fail loud: нет манифеста или роли нет в манифесте → :class:`ValueError`.
    Legacy-fallback на ``app/prompts/`` удалён (единый источник = pipelines).
    """
    try:
        base = build_system_prompt(
            pipeline,
            role,
            scope,
            allow_overlay_context=allow_overlay_context,
        )
    except (FileNotFoundError, KeyError) as e:
        raise ValueError(
            f"role '{role}' not resolvable in pipeline '{pipeline}': {e!r}. "
            f"Define it in .orchestra/pipelines/{pipeline}/pipeline.yaml + prompts/roles/{role}.md"
        ) from e
    rr = get_role(pipeline, role)
    is_orch = rr.is_orchestrator if rr is not None else is_orchestrator_role(role)
    kb = kb_index_block(
        scope,
        role=rr.name if rr is not None else role,
        is_orchestrator=is_orch,
        allow_overlay_context=allow_overlay_context,
    )
    if kb:
        base += f"\n\n{kb}"
    if is_orch:
        catalog = _roles_catalog_from_manifest(pipeline, role)
        if catalog:
            base += f"\n\n{catalog}"
    return _identity_last(base)


_IDENTITY_BLOCK = re.compile(r"\n*(<identity>\n.*?\n</identity>)\n*", re.S)


def _identity_last(prompt: str) -> str:
    """Move the per-agent `<identity>` block behind every static layer.

    Worker name and branch differ for each worker; everything before them is identical for
    one role and scope. Providers with automatic prefix caching (Codex/OpenAI) reuse a
    prefix only up to the first differing token, so the identity block sitting right after
    `<role>` made the whole module text a cache miss for every new worker.
    """
    match = _IDENTITY_BLOCK.search(prompt)
    if match is None:
        return prompt
    rest = (prompt[:match.start()] + "\n\n" + prompt[match.end():]).strip("\n")
    return f"{rest}\n\n{match.group(1)}"


def ORCHESTRATOR_SYSTEM_PROMPT(pipeline: str = DEFAULT_PIPELINE, scope: str = "") -> str:
    return ROLE_SYSTEM_PROMPT(pipeline, "orchestrator", scope)


def WORKER_SYSTEM_PROMPT(pipeline: str = DEFAULT_PIPELINE) -> str:
    return ROLE_SYSTEM_PROMPT(pipeline, "worker")



def _scaffold_role_docs(pipeline: str, cwd: str, role: str, feature: str = "") -> None:
    try:
        rr = get_role(pipeline, role)
    except FileNotFoundError:
        return
    if rr is None or not rr.docs_scaffold or rr.docs_dir is None:
        return
    dd = rr.docs_dir
    if dd.requires == "feature" and not feature:
        return
    rel = dd.path.replace("{feature}", feature) if feature else dd.path
    base_docs = (Path(cwd) / "docs_work").resolve()
    target = (base_docs / rel).resolve()
    try:
        target.relative_to(base_docs)
    except ValueError:
        logger.warning("scaffold: путь '%s' выходит за docs_work — пропуск", rel)
        return
    target.mkdir(parents=True, exist_ok=True)
    dashboard = target / "dashboard.md"
    if dashboard.exists() or not dd.template:
        return
    tpl = template_path(pipeline, dd.template)
    if not tpl.is_file():
        return
    content = tpl.read_text()
    if feature:
        content = content.replace("{feature}", feature)
    dashboard.write_text(content)


def _parse_custom_mcp(raw) -> dict:
    """Sanitize custom MCP servers (from DB JSON string or a dict).
    Returns a dict with the `orchestra` key stripped. Non-dict input -> {}."""
    if not raw:
        return {}
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            logger.warning("invalid mcp_servers_custom JSON; ignoring")
            return {}
    if not isinstance(raw, dict):
        logger.warning(f"mcp_servers_custom is not an object ({type(raw).__name__}); ignoring")
        return {}
    return {k: v for k, v in raw.items() if k != "orchestra"}


def _make_mcp_config(name: str, scope: str, role: str = "worker",
                     parent_name: str = "", extra: dict | None = None,
                     session_id: str = "", pipeline: str = "",
                     disabled_tools: list[str] | None = None) -> dict:
    role_spec = get_role(pipeline or get_active_pipeline(scope), role)
    denied = parse_disabled_tools(disabled_tools)
    denied = sorted(set(denied) | set(role_spec.disabled_tools if role_spec else []))
    env = {
        "ORCHESTRA_DISABLED_TOOLS": json.dumps(denied),
        **MCP_BASE_ENV,
        "ORCHESTRA_URL": os.environ.get("ORCHESTRA_URL", "http://127.0.0.1:8888"),
        "ORCHESTRA_SCOPE": scope,
        "ORCHESTRA_ROLE": role,
        "ORCHESTRA_ACCESS_MODE": "reducer" if role == "reducer" else "full",
        "WORKER_NAME": name,
        "PARENT_NAME": parent_name,
        # Имя агент может сменить, id — нет. Всё, что СОХРАНЯЕТСЯ и сравнивается позже
        # (держатель тест-лока), обязано опираться на него, а не на имя (#82).
        "ORCHESTRA_SESSION_ID": session_id,
    }
    # Match the server's admission checks without passing any Hub credentials.
    for key in ("ORCHESTRA_STUDIO_PATH_TOKENS", "ORCHESTRA_HUB_PROJECTS_FILE"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    from app.mcp_proof import PROOF_ENV, issue_mcp_proof

    proof = issue_mcp_proof(session_id)
    if proof:
        env[PROOF_ENV] = proof
    cfg = {"orchestra": {"command": MCP_STDIO_CMD[0], "args": MCP_STDIO_CMD[1:], "env": env, "alwaysLoad": True}}
    if extra:
        for k, v in extra.items():
            if k == "orchestra":
                logger.warning("custom MCP server 'orchestra' would override Orchestra MCP — ignored")
                continue
            cfg[k] = v
    return cfg


def _crosses_repo_boundary(parent_dir: str, child_repo: str) -> bool:
    """Родитель и ребёнок в РАЗНЫХ репозиториях? Спрашиваем git, а не сравниваем пути.

    Каталог `seedon/site` лежит внутри `seedon`, но это другой репозиторий; префиксное
    сравнение путей ответило бы «тот же» (#69). Не смогли определить — считаем, что
    граница НЕ пересечена: тогда исходная ошибка о ненайденной ветке уйдёт наверх как есть,
    без выдуманного объяснения.
    """
    try:
        return repo_root(parent_dir) != repo_root(child_repo)
    except Exception as exc:
        logger.warning("не смог сравнить репозитории '%s' и '%s': %s", parent_dir, child_repo, exc)
        return False


# Detached API responses otherwise expose internal ownership columns from sessions.*.
_SPAWN_COLUMNS = ("spawn_repo_path", "spawn_git_common_dir")


def _removal_repo(worktree: str, branch: str | None, spawn_repo: str, scope: str,
                  common_dir: str, *, force: bool, session_id: str,
                  name: str) -> tuple[str, Callable[[], str | None] | None]:
    """Never let Git discover a parent of a damaged checkout or routing scope."""
    try:
        if spawn_repo or common_dir:
            if (not isinstance(spawn_repo, str) or not Path(spawn_repo).is_absolute()
                    or common_dir != str(Path(spawn_repo) / ".git")):
                raise WorktreeRemovalError("inconsistent worker repository identity")
            bounded_git_env(spawn_repo)
        if not os.path.lexists(Path(worktree) / ".git"):
            if spawn_repo:
                return spawn_repo, None
            # A legacy scope is a candidate only if it is itself a primary root.
            # remove_worktree requires the managed path, branch and registry too.
            if scope and (Path(scope) / ".git").is_dir():
                bounded_git_env(scope)
                return scope, None
            if force and os.path.lexists(worktree):
                from app.worktree_owner import legacy_removal_repo
                return legacy_removal_repo(session_id, scope, name, worktree, branch or "")
            return "", None
        identity = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir",
             "--abbrev-ref", "HEAD"],
            cwd=worktree, env=bounded_git_env(worktree), check=True, timeout=5,
            capture_output=True, text=True,
        )
        common, current_branch = identity.stdout.splitlines()
        repo = Path(common).parent.resolve()
        if (spawn_repo and str(repo) != spawn_repo) or (branch and current_branch != branch):
            raise WorktreeRemovalError("worker repository or branch changed before removal")
        return str(repo), None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise WorktreeRemovalError(f"cannot identify worker checkout: {error}") from error


OWNERSHIP_MARKER = "\n\n## Directory ownership\n"
# Opening tag only: the number of newlines before it varies between the spawn path and
# refresh_worker_memory (app/prompting.py:27 matches it as `\n*<worker-memory>`).
WORKER_MEMORY_MARKER = "<worker-memory>"


def ownership_block(owned_dirs: list[str]) -> str:
    """The generated directory-ownership suffix. Single owner of its wording."""
    if not owned_dirs:
        return ""
    lines = "\n".join(f"- {d}/" for d in owned_dirs)
    return (OWNERSHIP_MARKER +
            "Expected work areas (advisory, not an edit allowlist):\n"
            f"{lines}\n"
            "Edit other files needed for the approved task within your worktree. "
            "Respect explicit task exclusions and coordinate overlapping changes.")


def replace_ownership_block(
    prompt: str, before: list[str], after: list[str],
) -> tuple[str, bool]:
    """Swap the generated ownership block for the one ``after`` produces.

    Ownership lives in two places — the ``sessions.owned_dirs`` column and this block
    inside the stored prompt — so a migration that fixes only the column leaves the
    worker reading the old paths.

    The block is matched WHOLE, reconstructed from ``before``, not located by its
    heading: operator task text may quote "## Directory ownership" followed by a
    bullet, and a heading search would rewrite that quotation while leaving the real
    generated suffix untouched. Returns ``(prompt, False)`` when the exact block is
    absent, so the caller can report a drifted prompt instead of guessing at it.
    """
    old_block = ownership_block(before)
    if not old_block:
        return prompt, False
    # Worker memory is appended AFTER the ownership suffix and is written by the worker
    # itself, so it can quote a whole ownership block. Searching the full prompt would let
    # `rpartition` rewrite that quotation and leave the real block — the one assemble_prompt
    # keeps — untouched. Only the region before the memory can hold the generated block.
    body, memory_separator, memory = prompt.partition(WORKER_MEMORY_MARKER)
    if old_block not in body:
        # Upgrade only the exact historical generated suffix, never free-form exclusions.
        lines = "\n".join(f"- {d}/" for d in before)
        old_block = (OWNERSHIP_MARKER +
                     "You OWN these directories — edit ONLY files under them:\n"
                     f"{lines}\n"
                     "Do NOT touch files outside your owned directories. "
                     "If the task requires it — STOP and ask the orchestrator.")
        if old_block not in body:
            return prompt, False
    head, _, tail = body.rpartition(old_block)
    return head + ownership_block(after) + tail + memory_separator + memory, True


_RESTART_REPLAY_LIMIT = 20_000


def restart_notice_text(row: dict) -> str:
    """Wake-up text for an agent whose turn a restart cut off.

    Without a native session id the runtime starts an empty conversation, so the messages of
    the cut turn are replayed: otherwise the agent wakes up without its task (V-919).
    """
    text = (
        "[system] Orchestra server restarted while your turn was running. "
        + platform_interruption_notice("Orchestra restart", row.get("task_id") or "")
        + " Commands running inside the turn may have been stopped; background jobs created with "
        "bg_create keep running and report as usual. Continue your task from where you "
        "stopped: check files and external action outcomes first and do not blindly repeat "
        "the last operation."
    )
    if row.get("session_id"):
        return text + " The saved conversation was restored."
    from app.db import _conn
    with _conn() as c:
        last_end = c.execute(
            "SELECT COALESCE(MAX(id), 0) FROM logs WHERE session_id=? AND type='status' "
            "AND content LIKE 'turn ended%'", (row["id"],),
        ).fetchone()[0]
        messages = [r[0] for r in c.execute(
            "SELECT content FROM logs WHERE session_id=? AND type='user_message' AND id>? "
            "ORDER BY id", (row["id"], last_end),
        ).fetchall()]
    if not messages:
        return text
    replay = "\n\n---\n\n".join(messages)
    if len(replay) > _RESTART_REPLAY_LIMIT:
        replay = "…" + replay[-_RESTART_REPLAY_LIMIT:]
    return (
        text + " The conversation could not be restored because the turn was cut before "
        "it was saved. Messages of that turn, oldest first:\n\n" + replay
    )


class SessionManager:
    def __init__(self):
        self.sessions: dict[str, AgentSession] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._persistent_spawn_lock = asyncio.Lock()
        self._spawn_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._scope_ownership_locks: dict[str, asyncio.Lock] = {}
        self._background_cleanup_tasks: set[asyncio.Task] = set()
        # wired callback (set by tg_bridge.start_bridge) — manager does not import tg_bridge
        self.tg_topics_remover: Optional[Callable[[list[str]], Awaitable[dict]]] = None
        # #220 T2 / PR-1B: DrainController owns OPEN -> SOFT_DRAIN -> COMMITTING state.
        from app.restart_drain import DrainController

        self.drain = DrainController(self)
        # #237 T3: sessions this restart attempt already handed to systemd. Objects, not ids:
        # a rollback has to reach their backends, and an abandoned restart may leave them out
        # of `self.sessions`.
        self._defer_restart_wake: bool = False
        self._deferred_restart_wakes: list[tuple[tuple, dict]] = []
        self._restart_wake_tasks: set[asyncio.Task] = set()

    def set_defer_restart_wake(self, defer: bool) -> None:
        """Gate restart-wake task creation during lifespan startup until HTTP is ready."""
        self._defer_restart_wake = bool(defer)
        if not defer:
            self._deferred_restart_wakes.clear()

    def _spawn_restart_wake(self, *args, **kwargs):
        session = args[0]
        task = spawn_supervised(
            self._inject_restart_orchestra_wake(*args, **kwargs),
            f"пробуждение после рестарта для {session.name}",
        )
        if isinstance(task, asyncio.Task):
            self._restart_wake_tasks.add(task)
            task.add_done_callback(self._restart_wake_tasks.discard)
        return task

    def schedule_deferred_restart_wakes(self) -> list[asyncio.Task]:
        """Schedule restart-wake tasks deferred during startup once HTTP is ready."""
        pending = list(self._deferred_restart_wakes)
        self._deferred_restart_wakes.clear()
        self._defer_restart_wake = False
        tasks: list[asyncio.Task] = []
        for args, kwargs in pending:
            task = self._spawn_restart_wake(*args, **kwargs)
            if isinstance(task, asyncio.Task):
                tasks.append(task)
        return tasks

    async def cancel_restart_wake_tasks(self) -> None:
        """Cancel any tracked restart-wake tasks on shutdown without clearing DB markers."""
        self._deferred_restart_wakes.clear()
        self._defer_restart_wake = False
        tasks = [task for task in list(self._restart_wake_tasks) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._restart_wake_tasks.clear()


    @property
    def draining(self) -> bool:
        return self.drain.is_draining

    @draining.setter
    def draining(self, value: bool) -> None:
        if value:
            self.drain.begin_committing()
        else:
            self.drain.reset_to_open()

    def begin_drain(self) -> None:
        """Закрыть приём новых ходов. СИНХРОННО — в этом весь смысл.

        Ни одного `await` здесь быть не должно: флаг обязан встать раньше, чем цикл
        событий отдаст управление кому-то ещё. Иначе ход, уже прошедший проверку
        гейта, успеет присвоить себе RUNNING после того, как дренаж снял снимок
        живых ходов, и попадёт под сигнал как раз тот, кого дренаж защищал.
        """
        self.drain.begin_committing()

    def end_drain(self) -> None:
        """Открыть приём обратно. Нужен тестам, отмене soft-drain и отменённому рестарту."""
        if self.drain.reset_to_open():
            self.drain.rearm_durable_queues()

    def get_session_lock(self, session_id: str) -> asyncio.Lock:
        locks = getattr(self, "_session_locks", None)
        if locks is None:
            locks = self._session_locks = {}
        if session_id not in locks:
            locks[session_id] = asyncio.Lock()
        return locks[session_id]

    def start_background_tasks(self) -> None:
        # log retention REMOVED by owner decision: agent history is research data. The old
        # `_periodic_db_cleanup` dropped logs older than 7 days every 6h, silently destroying
        # every transcript past a week while `sessions` rows survived since May. Never restore
        # Never under pytest: every TestClient(app) enters lifespan, and a test that points
        # app.db at a temporary database while WORKTREE_ROOT still points at the real
        # checkout deletes every clean working copy of every project (.orchestra/tasks/62 —
        # reproduced: one green `pytest tests/test_build_signal.py` erased both decoys).
        if "pytest" in sys.modules:
            logger.warning("worktree cleanup task not started: running under pytest")
            return
        from app.bg_jobs import bg_manager
        bg_manager.watchdog.start()
        if not getattr(self, '_wt_cleanup_task', None) or self._wt_cleanup_task.done():
            self._wt_cleanup_task = asyncio.create_task(self._periodic_worktree_cleanup())
        if not getattr(self, '_hub_sweep_task', None) or self._hub_sweep_task.done():
            self._hub_sweep_task = asyncio.create_task(self._periodic_hub_sweep())
        if not getattr(self, '_rules_link_task', None) or self._rules_link_task.done():
            self._rules_link_task = asyncio.create_task(self._periodic_rules_link())
        if not getattr(self, '_temp_rules_task', None) or self._temp_rules_task.done():
            self._temp_rules_task = asyncio.create_task(self._periodic_temp_rules())
        if not getattr(self, '_claude_history_usage_task', None) or self._claude_history_usage_task.done():
            self._claude_history_usage_task = asyncio.create_task(
                self._periodic_claude_history_usage()
            )

    @staticmethod
    def _ownership_prompt(owned_dirs: list[str]) -> str:
        return ownership_block(owned_dirs)

    @classmethod
    def _without_ownership_prompt(cls, prompt: str) -> str:
        """Remove the generated ownership suffix while preserving other prompt text."""
        marker = "\n\n## Directory ownership\n"
        before, separator, _rest = prompt.partition(marker)
        return before.rstrip() if separator else prompt.rstrip()

    def validate_owned_dirs_transition(
        self, session: AgentSession, owned_dirs: list[str],
    ) -> list[str]:
        """Normalize advisory work areas; overlap is not an authorization failure."""
        return parse_owned_dirs(owned_dirs)

    def _transition_prompt(
        self, session: AgentSession, owned_dirs: list[str],
    ) -> tuple[str, str | None]:
        """Build a prompt with only the ownership block for the new task."""
        old_prompt = session._current_prompt or session.system_prompt or ""
        prompt_without_memory = worker_templates.strip_index_block(
            temp_rules.strip_block(strip_worker_memory(old_prompt))
        )
        new_ownership = self._ownership_prompt(owned_dirs)
        prompt = self._without_ownership_prompt(prompt_without_memory) + new_ownership
        if session.prompt_overlay is None:
            new_overlay = None
        else:
            new_overlay = self._without_ownership_prompt(session.prompt_overlay) + new_ownership
        # Scope is the parent's routing namespace, which may own a different Git
        # repository. Existing workers without a recorded worktree still have their
        # own checkout in cwd; do not load/refuse memory from the parent's project.
        prompt = refresh_worker_memory(
            prompt, session.name, session.role, session.scope,
            session.worktree_path or session.cwd,
            allow_absent_project=True,
        )
        prompt = worker_templates.with_index_block(
            prompt,
            scope=session.scope,
            pipeline=session.pipeline or DEFAULT_PIPELINE,
            role=session.role,
            is_orchestrator=session.is_orchestrator,
        )
        return prompt, new_overlay

    # ── Session CRUD ──

    async def create_session(self, name: str, scope: str, cwd: str, model: str,
                             system_prompt: str = "", use_worktree: bool = False,
                             repo_path: str | None = None, is_orchestrator: bool = False,
                             role: str = "", task_id: str = "", description: str = "",
                             base_branch: str = "",
                             parent_id: str = "", parent_name: str = "",
                             mcp_servers: dict | None = None,
                             disabled_tools: list[str] | None = None,
                             pipeline: str = "", profile: str = "",
                             docs_feature: str = "",
                             owned_dirs: list | None = None,
                             tg_topic: bool = False,
                             planned_initial_turn: bool = False,
                             initial_task_title: str = "",
                             initial_delivery_id: str = "",
                             auto_task_title: str = "",
                             auto_task_priority: int = 2,
                             auto_task_acceptance_command: str = "",
                             model_policy_override_reason: str = "",
                             model_reason: str = "", standalone: bool = False,
                             effort_override: str | None = None,
                             persistent_deadline_seconds: int | None = None,
                             *, claude_profile_surface: str | None = None,
                             accept_criterion: str = "", accept_command: str = "",
                             accept_env: str = "", acceptance_actor: dict | None = None) -> AgentSession:
        normalized_scope = scope.rstrip("/")
        key = (normalized_scope, name)
        lock = self._spawn_locks.setdefault(key, asyncio.Lock())
        async with lock, AsyncExitStack() as reservations:
            return await self._create_session_locked(
                reservations=reservations,
                name=name,
                scope=normalized_scope,
                cwd=cwd,
                model=model,
                system_prompt=system_prompt,
                use_worktree=use_worktree,
                repo_path=repo_path,
                is_orchestrator=is_orchestrator,
                role=role,
                task_id=task_id,
                description=description,
                base_branch=base_branch,
                parent_id=parent_id,
                parent_name=parent_name,
                mcp_servers=mcp_servers,
                disabled_tools=disabled_tools,
                pipeline=pipeline,
                profile=profile,
                docs_feature=docs_feature,
                owned_dirs=owned_dirs,
                tg_topic=tg_topic,
                planned_initial_turn=planned_initial_turn,
                initial_task_title=initial_task_title,
                initial_delivery_id=initial_delivery_id,
                auto_task_title=auto_task_title,
                auto_task_priority=auto_task_priority,
                auto_task_acceptance_command=auto_task_acceptance_command,
                accept_criterion=accept_criterion, accept_command=accept_command,
                accept_env=accept_env, acceptance_actor=acceptance_actor,
                model_policy_override_reason=model_policy_override_reason,
                model_reason=model_reason,
                claude_profile_surface=claude_profile_surface,
                standalone=standalone,
                effort_override=effort_override,
                persistent_deadline_seconds=persistent_deadline_seconds,
            )

    async def _create_session_locked(self, reservations: AsyncExitStack, name: str, scope: str, cwd: str, model: str,
                             system_prompt: str = "", use_worktree: bool = False,
                             repo_path: str | None = None, is_orchestrator: bool = False,
                             role: str = "", task_id: str = "", description: str = "",
                             base_branch: str = "",
                             parent_id: str = "", parent_name: str = "",
                             mcp_servers: dict | None = None,
                             disabled_tools: list[str] | None = None,
                             pipeline: str = "", profile: str = "",
                             docs_feature: str = "",
                             owned_dirs: list | None = None,
                             tg_topic: bool = False,
                             planned_initial_turn: bool = False,
                             initial_task_title: str = "",
                             initial_delivery_id: str = "",
                             auto_task_title: str = "",
                             auto_task_priority: int = 2,
                             auto_task_acceptance_command: str = "",
                             model_policy_override_reason: str = "",
                             model_reason: str = "",
                             standalone: bool = False,
                             effort_override: str | None = None,
                             persistent_deadline_seconds: int | None = None,
                             *, claude_profile_surface: str | None = None,
                             accept_criterion: str = "", accept_command: str = "",
                             accept_env: str = "", acceptance_actor: dict | None = None) -> AgentSession:
        scope = scope.rstrip("/")
        cwd = cwd.rstrip("/")
        if (task_id or "").strip() and (auto_task_title or "").strip():
            raise ValueError("task_id and auto_task_title are mutually exclusive")
        model = resolve_model(model)
        if effort_override == "persistent":
            require_persistent_worker(model, is_orchestrator=is_orchestrator or standalone,
                                      role=role or "worker", name=name)
        elif effort_override and persistent_deadline_seconds is not None:
            raise PersistentModeError("persistent_deadline_seconds requires persistent effort")
        if standalone and (parent_name or parent_id):
            raise ValueError("standalone sessions cannot have a parent")
        if effort_override not in (None, "persistent"):
            validate_effort_override(model, effort_override, standalone=standalone)
        from app.models import HUB_CLAUDE56_MODELS, claude_profile_for_model, validate_model_reason

        route_context = dict(role=role, pipeline=pipeline or DEFAULT_PIPELINE, scope=scope, task_id=task_id)
        # A direct Claude worker may target a separately pinned repository.
        model_reason = validate_model_reason(
            model, model_reason, **route_context,
            repo_path=repo_path if repo_path and model in HUB_CLAUDE56_MODELS else "",
        )
        # #366: agent-spawned workers are gated by the `agents` level; anything
        # created from the dashboard (orchestrators, manual sessions) — by the
        # `dashboard` level. Internal routes never pass through here.
        # Capture the server's admission decision before automatic parenting.
        surface = "agents" if parent_name else "dashboard"
        if claude_profile_for_model(model):
            if claude_profile_surface is not None:
                if claude_profile_surface not in ("agents", "dashboard"):
                    raise ValueError("Invalid Claude profile admission surface")
                surface = claude_profile_surface
            claude_profile_surface = surface
        else:
            claude_profile_surface = None
        if surface == "agents":
            ensure_spawn_allowed(model, model_reason=model_reason, **route_context)
        else:
            # Isolated accounts enforce `allowed_scopes` and pinned scopes enforce
            # `scope_policies` against the session scope.
            ensure_dashboard_visible(model, **scope_gate_kwargs(model, scope))
        if not Path(cwd).is_dir():
            raise ValueError(f"cwd does not exist: {cwd}")
        spawn_repo_path = ""
        spawn_git_common_dir = ""
        existing = get_session_by_name(name, scope)
        if existing:
            raise _name_conflict(name, existing)
        if use_worktree and not repo_path:
            raise ValueError("repo_path required when use_worktree=True")
        if use_worktree:
            repo_root = validate_repo_root(repo_path)
            repo_path = str(repo_root)
            spawn_repo_path = repo_path
            spawn_git_common_dir = str((repo_root / ".git").resolve())

        # Явно ли указана роль: генерик-воркер (role не задан) валидируется как
        # unrouted (child_role="") — им управляет allow_unrouted_workers родителя.
        explicit_role = bool(role)
        if not role:
            role = "orchestrator" if is_orchestrator else "worker"

        # Активный пайплайн: явный аргумент главнее, иначе наследуем от родителя
        # (или DEFAULT_PIPELINE для корня). parent_name тут — только явно переданный;
        # для воркеров без parent_name он доразрешается ниже (auto-find).
        explicit_pipeline = bool(pipeline)
        parent_pipeline = self._resolve_pipeline(parent_name, scope) if parent_name else ""
        pipeline = pipeline or get_active_pipeline(scope, parent_pipeline=parent_pipeline)

        # Активный профиль Claude: явный аргумент главнее, иначе наследуем от
        # родителя (пусто для корня → env процесса). Зеркало логики pipeline.
        explicit_profile = bool(profile)
        parent_profile = self._resolve_profile(parent_name, scope) if parent_name else ""
        profile = profile or get_active_profile(scope, parent_profile=parent_profile)

        # R1: is_orchestrator из манифеста (kind), fallback на frozenset апстрима.
        is_orch = self._role_is_orchestrator(pipeline, role)

        disabled_tools = parse_disabled_tools(disabled_tools)

        # Work areas describe expected edits; separate worktrees may overlap.
        owned_dirs = parse_owned_dirs(owned_dirs)

        if not standalone and not parent_name and not is_orch:
            parent_name = self._find_orchestrator_name(scope) or ""
            if parent_name and not explicit_pipeline:
                # Доразрешили родителя авто-поиском — воркер наследует его пайплайн.
                parent_pipeline = self._resolve_pipeline(parent_name, scope)
                pipeline = get_active_pipeline(scope, parent_pipeline=parent_pipeline)
                is_orch = self._role_is_orchestrator(pipeline, role)
            if parent_name and not explicit_profile:
                # Тот же авто-найденный родитель — воркер наследует и его профиль.
                parent_profile = self._resolve_profile(parent_name, scope)
                profile = get_active_profile(scope, parent_profile=parent_profile)

        prompt_overlay = "\n\n" + system_prompt if system_prompt else ""
        if not is_orch:
            prompt_overlay += self._ownership_prompt(owned_dirs)
        # The final branch and worktree are available immediately before start().
        prompt = ""

        if not parent_id and parent_name:
            p_session = self.get_by_name(parent_name, scope)
            if p_session:
                parent_id = p_session.id

        # R2: валидация спавна ДО любых side-effects (worktree/start). Единственный
        # источник прав — манифест пайплайна: другого пути принятия решения о спавне
        # в коде нет. Нет манифеста → FileNotFoundError пробрасывается
        # (fail loud, единый источник = .orchestra/pipelines/).
        parent_role = self._resolve_role(parent_name, scope) if parent_name else ""
        validate_spawn(pipeline, parent_role, role if explicit_role else "")

        # Recheck the effective inherited identity before quota, task or worktree
        # allocation; the early request check used only the requested pipeline.
        ensure_hub_worker_allowed(model, role=role, pipeline=pipeline, scope=scope, task_id=task_id)
        ensure_hub_orchestrator_allowed(model, is_orchestrator=is_orch, role=role)

        bt = execution_backend_for_model(model)
        rr = get_role(pipeline, role)
        effort = effort_override or resolve_effort(getattr(rr, "effort", None), model, bt, at_spawn=True)
        persistent = effort == "persistent"
        if persistent:
            require_persistent_worker(model, is_orchestrator=is_orch or is_orchestrator or standalone,
                                      role=role, name=name)
            if persistent_deadline_seconds is None:
                persistent_deadline_seconds = 7200
            if type(persistent_deadline_seconds) is not int or not 600 <= persistent_deadline_seconds <= 21600:
                raise PersistentModeError("persistent_deadline_seconds must be in 600..21600")
            # Hold across every await through publication, independently of name/scope.
            if self._persistent_spawn_lock.locked():
                raise PersistentModeError("another persistent worker is being admitted", 409)
            await reservations.enter_async_context(self._persistent_spawn_lock)
            if (any(getattr(s, "effort", None) == "persistent" and s.status != "archived"
                    for s in self.sessions.values()) or await asyncio.to_thread(has_persistent_worker)):
                raise PersistentModeError("another persistent worker is still non-archived", 409)
        elif persistent_deadline_seconds is not None:
            raise PersistentModeError("persistent_deadline_seconds requires persistent effort")

        from app import goal_writer

        task_identity = None
        goal_requested = bool(accept_criterion or accept_command or accept_env)
        requested_branch = base_branch.strip()
        command = goal_writer.command_alias(auto_task_acceptance_command, accept_command)
        if goal_requested:
            goal_writer.require_enabled()
            if task_id or not use_worktree or not repo_path:
                raise ValueError("a goal requires a new worktree task")
        if task_id:
            from app.tm import resolve_scoped_task_identity
            try:
                task_identity = await asyncio.to_thread(resolve_scoped_task_identity, scope, task_id)
            except ValueError as exc:
                if persistent:
                    raise PersistentModeError("persistent requires a valid bound task with acceptance_command") from exc
                raise
            command = await asyncio.to_thread(_check_spawn_task_owner, task_identity, scope)

        auto_title = (auto_task_title or "").strip()
        should_allocate_task = (
            (bool(auto_title) or (planned_initial_turn and not is_orch))
            and not task_id
        )
        if goal_requested and not should_allocate_task:
            raise ValueError("a goal requires automatic task allocation")
        if persistent:
            from app.acceptance import parse_acceptance_command
            from app.quota_gate import require_persistent_capacity

            if not (task_identity or should_allocate_task) or not (command or "").strip():
                raise PersistentModeError("persistent requires a task with a non-empty acceptance_command")
            try:
                parse_acceptance_command(command)
            except ValueError as exc:
                raise PersistentModeError("invalid persistent acceptance_command") from exc
            await require_persistent_capacity()
            prompt_overlay = PERSISTENT_PROMPT + prompt_overlay

        # Idle creation is a control action; gate only a planned initial turn.
        # Refuse before allocating a task, session or worktree (V-1036).
        # Delivery still rechecks admission if the gate closes after creation.
        from app.quota_gate import session_requires_quota

        if planned_initial_turn and session_requires_quota(backend_for_model(model), is_orchestrator=is_orch):
            from app.quota_gate import get_worker_admission, require_worker_admission

            require_worker_admission(await get_worker_admission(model))

        from app.hub_pool import require_hub_capacity

        await require_hub_capacity(model)

        # Резолв базовой ветки worktree по стратегии манифеста (DESIGN §10, B3).
        # Делаем ДО create_worktree, когда pipeline/role/parent_name уже определены.
        if use_worktree and repo_path:
            base_branch = self._resolve_base_branch(
                base_branch, pipeline, role, parent_name, scope, repo_path,
            )
            try:
                await asyncio.to_thread(
                    preflight_worktree_layout, repo_path, name,
                    public_task_ref(task_identity) if task_identity else task_id, base_branch,
                    allocating_task=should_allocate_task, scope=scope,
                )
            except WorktreeLayoutConflict as error:
                raise SpawnConflict(
                    str(error), "ORCHESTRA_LAYOUT_MISSING", {"code": "CHECK_PROJECT_LAYOUT"},
                ) from error

        allocated_task_id = None
        if should_allocate_task:
            from app.tm import create_task_for_scope, resolve_scoped_task_identity
            task_request_key = (
                f"spawn:{initial_delivery_id.strip()}"
                if initial_delivery_id and initial_delivery_id.strip()
                else ""
            )
            task_title = (
                auto_title
                or initial_task_title.strip()
                or description.strip()
                or f"Work for {name}"
            )
            create_kwargs: dict[str, Any] = {}
            if auto_task_priority != 2:
                create_kwargs["priority"] = auto_task_priority
            if (auto_task_acceptance_command or "").strip():
                create_kwargs["acceptance_command"] = auto_task_acceptance_command.strip()
            if goal_requested:
                create_kwargs.update(
                    accept_criterion=accept_criterion, accept_command=accept_command,
                    accept_env=accept_env, acceptance_actor=acceptance_actor,
                    goal_source=goal_writer.Source(repo_path, f"refs/heads/{base_branch}", requested_branch),
                )
            if task_request_key:
                create_kwargs["request_key"] = task_request_key
            created = await asyncio.to_thread(
                create_task_for_scope, scope, task_title, **create_kwargs,
            )
            task_identity = await asyncio.to_thread(
                resolve_scoped_task_identity, scope, created.get("par") or str(created["par_number"]),
            )
            allocated_task_id = task_identity["id"]
        if task_identity:
            task_id = public_task_ref(task_identity)

        # Root orchestrators and Argon agents get a dedicated TG topic so users can message them
        # directly from Telegram without knowing worker names
        if (is_orch and not parent_name) or "argon" in (model or "").lower():
            tg_topic = True

        custom_mcp = _parse_custom_mcp(mcp_servers)
        session_id = str(uuid.uuid4())
        session = AgentSession(
            id=session_id, name=name, scope=scope, cwd=cwd, model=model,
            system_prompt=prompt, prompt_overlay=prompt_overlay, role=role,
            parent_id=parent_id, parent_name=parent_name,
            pipeline=pipeline, profile=profile,
            color="" if is_orch else self._pick_color(scope),
            mcp_servers=_make_mcp_config(name, scope, role, parent_name=parent_name,
                                         extra=custom_mcp, session_id=session_id,
                                         pipeline=pipeline, disabled_tools=disabled_tools),
            disabled_tools=parse_disabled_tools(disabled_tools),
            mcp_servers_custom=custom_mcp,
            backend_type=bt, effort=effort, task_id=task_id, description=description,
            effort_pinned=is_effort_override(model, effort_override),
            persistent_deadline_at=time.time() + persistent_deadline_seconds if persistent else None,
            base_branch=base_branch,
            owned_dirs=owned_dirs,
            model_reason=model_reason,
            claude_profile_surface=claude_profile_surface,
            tg_topic=tg_topic,
        )
        session.is_orchestrator = is_orch
        session._template_hash = prompt_template_hash(role)
        session._spawn_warning = ""
        session._spawn_repo_path = spawn_repo_path
        session._spawn_git_common_dir = spawn_git_common_dir
        session._auto_created_task = allocated_task_id is not None

        prepared_worktree = None

        async def prepare() -> None:
            nonlocal prepared_worktree
            if use_worktree and repo_path:
                # Worktree-конфиг из манифеста (симлинки + copies). Нет манифеста
                # → None → create_worktree использует upstream-fallback (PROJECT_FILES).
                try:
                    worktree_cfg = get_worktree_config(pipeline)
                except FileNotFoundError:
                    worktree_cfg = None
                wt = await asyncio.to_thread(
                    create_worktree, repo_path, name, task_id, base_branch, worktree_cfg,
                    include_dotenv=backend_for_model(model) != "hub",
                )
                prepared_worktree = wt
                session.cwd = wt.path
                session.worktree_path = wt.path
                session.branch = wt.branch
                try:
                    _rr = get_role(pipeline, role)
                    _skills = _rr.skills if _rr else None
                except FileNotFoundError:
                    _skills = None
                if bt == "claude" and _skills and _skills != "all":
                    await asyncio.to_thread(inject_skills_to_worktree, _skills, wt.path)

            else:
                await asyncio.to_thread(private_folder.ensure_main_private, session.cwd)

            try:
                await asyncio.to_thread(
                    _scaffold_role_docs, pipeline, session.cwd, role, docs_feature)
            except Exception:
                logger.warning("docs scaffold failed for role '%s'", role)

            session.system_prompt, session.prompt_overlay = self.assemble_prompt(
                pipeline=pipeline, role=role, scope=scope, is_orch=is_orch,
                name=name, owned_dirs=owned_dirs,
                branch=session.branch or session.base_branch,
                stored_overlay=session.prompt_overlay, old_prompt="",
                repository_path=session.worktree_path or "",
                # Apply the same proof as resume only to the actual prepared worktree.
                _resume_cwd=session.cwd if prepared_worktree else "",
                parent_name=parent_name,
            )
            if not session.is_root_orchestrator:
                session.on_idle = self._make_idle_callback(scope)
                session.on_turn_blocked = self._make_quota_blocked_callback(scope)

            await session.start(persist=False)

        async def compensate() -> None:
            errors: list[str] = []
            try:
                await session.abort_unpublished()
            except Exception as error:
                errors.append(f"session abort: {type(error).__name__}: {error}")
            if prepared_worktree is not None and repo_path:
                try:
                    await asyncio.to_thread(
                        discard_prepared_worktree, repo_path, prepared_worktree,
                    )
                except Exception as error:
                    errors.append(f"Git cleanup: {type(error).__name__}: {error}")
            if allocated_task_id is not None:
                try:
                    from app.tm import discard_unbound_task
                    await asyncio.to_thread(discard_unbound_task, allocated_task_id)
                except Exception as error:
                    errors.append(f"task cleanup: {type(error).__name__}: {error}")
            if errors:
                raise RuntimeError("; ".join(errors))

        async def compensate_after(error: BaseException) -> None:
            try:
                await compensate()
            except Exception as cleanup_error:
                raise RuntimeError(
                    f"spawn failed ({type(error).__name__}: {error}); "
                    f"compensation failed: {cleanup_error}"
                ) from error

        prepare_task = asyncio.create_task(prepare())
        prepare_cancelled = await _wait_owned_task(prepare_task)
        try:
            prepare_task.result()
        except BaseException as prepare_error:
            primary_error = prepare_cancelled or prepare_error
        else:
            primary_error = prepare_cancelled
        if primary_error is not None:
            cleanup_task = asyncio.create_task(compensate_after(primary_error))
            await _wait_owned_task(cleanup_task)
            cleanup_task.result()
            raise primary_error

        async def finalize() -> AgentSession:
            try:
                await asyncio.to_thread(
                    publish_ready_session, session._to_db_dict(), task_identity,
                )
            except BaseException as publish_error:
                await compensate_after(publish_error)
                if isinstance(publish_error, sqlite3.IntegrityError):
                    if persistent and "sessions.effort" in str(publish_error):
                        raise PersistentModeError("another persistent worker is still non-archived", 409) from publish_error
                    owner = get_session_by_name(name, scope)
                    if owner:
                        raise _name_conflict(name, owner) from publish_error
                if task_identity and "is already assigned to worker" in str(publish_error):
                    await asyncio.to_thread(_check_spawn_task_owner, task_identity, scope)
                    raise ValueError("task assignment changed; re-read the task before spawning") from publish_error
                raise

            self.sessions[session.id] = session
            self._arm_persistent_deadline(session)
            return session

        finalize_task = asyncio.create_task(finalize())
        await _wait_owned_task(finalize_task)
        return finalize_task.result()

    def _arm_persistent_deadline(self, session: AgentSession) -> None:
        if getattr(session, "effort", None) != "persistent":
            return
        session.cancel_persistent_timer()
        session._persistent_timer = session._spawn_bg(self._watch_persistent_deadline(session))

    async def _watch_persistent_deadline(self, session: AgentSession) -> None:
        from app import turn_signals

        while remaining := session.persistent_time_left():
            # Recheck UTC after a clock correction, including across web restarts.
            await asyncio.sleep(min(remaining, 30))
        if self.sessions.get(session.id) is not session:
            return
        notice = "Persistent deadline expired. Worker stopped. Commits and worktree preserved."
        try:
            await asyncio.wait_for(session.interrupt(), timeout=10)
        except Exception as exc:
            session._log("error", f"Deadline interrupt failed ({type(exc).__name__}), disconnecting")
            try:
                await asyncio.wait_for(session._disconnect_backend(), timeout=10)
            except Exception:
                notice = "Persistent deadline expired. Stop unconfirmed, check this worker immediately."
                logger.exception("Persistent deadline disconnect failed for %s", session.name)
            else:
                session._finish_failed_running_turn("persistent deadline expired")
        session._log("status", notice)
        # Manual interrupt suppresses the normal idle report. Use a durable, restart-stable key.
        signal = await asyncio.to_thread(
            turn_signals.record, key=f"persistent-deadline:{session.id}",
            worker_session_id=session.id, worker_name=session.name, scope=session.scope,
            turn_ok=False, stop_reason="persistent_deadline", summary=notice,
        )
        if signal is not None:
            await turn_signals.deliver_due(self, [signal])

    async def _auto_switch_before_delivery(self, session: AgentSession) -> None:
        if getattr(session, "effort", None) == "persistent":
            session._check_persistent_deadline()
        if not getattr(session, "loaded", True):
            durable = await asyncio.to_thread(get_session, session.id)
            if durable:
                session.branch = durable.get("branch") or session.branch
                session.base_branch = durable.get("base_branch") or session.base_branch
                session.task_id = durable.get("task_id") or ""
                session.needs_switch = bool(durable.get("needs_switch") or 0)
        if (
            not session.needs_switch
            and getattr(session, "task_id", "")
            and session.status == AgentStatus.IDLE
        ):
            from app import tm

            if await asyncio.to_thread(
                tm.task_binding_is_cancelled, session.scope, session.task_id,
            ):
                # Cancelled task = closed, like after a complete merge: the next delivery
                # starts a fresh branch instead of hitting "already bound" (V-996).
                await self.persist_lifecycle(
                    session, branch=session.branch, base_branch=session.base_branch,
                    task_id="", needs_switch=True,
                )
        if not session.needs_switch:
            return
        if getattr(session, "effort", None) == "persistent":
            raise PersistentModeError("persistent worker cannot start an unbound task", 403)
        lifecycle = await asyncio.to_thread(self.lifecycle_quarantine, session)
        if lifecycle:
            raise LifecycleQuarantineError(lifecycle)
        if session.status != AgentStatus.IDLE:
            raise RuntimeError(
                f"worker is {session.status.value} — cannot auto-switch before delivery"
            )
        if not session.worktree_path:
            raise RuntimeError("auto-switch failed: session has no worktree")

        async with session._lifecycle_lock:
            if not session.needs_switch:
                return
            if session.status != AgentStatus.IDLE:
                raise RuntimeError(
                    f"worker is {session.status.value} — cannot auto-switch before delivery"
                )

            from app.workspace import inspect_worktree_identity, switch_worktree_branch

            try:
                base_branch = await asyncio.to_thread(
                    resolve_git_base_branch,
                    session.worktree_path,
                    session.base_branch,
                )
            except Exception as error:
                raise RuntimeError(
                    f"auto-switch failed: base resolution raised {err_text(error)}"
                ) from error
            new_branch = next_adhoc_branch(session.name)
            try:
                result = await asyncio.to_thread(
                    switch_worktree_branch,
                    session.worktree_path,
                    new_branch,
                    base_branch,
                    force=True,
                    expect_absent=True,
                )
            except Exception as error:
                detail = err_text(error)
                try:
                    actual_branch, _actual_head = await asyncio.to_thread(
                        inspect_worktree_identity, session.worktree_path,
                    )
                except Exception as inspect_error:
                    inspect_detail = err_text(inspect_error)
                    detail = f"{detail}; actual Git state unavailable: {inspect_detail}"
                else:
                    # A failed Git operation is expected to roll back. Do not rewrite
                    # ownership or lifecycle unless Git reports that rollback itself failed.
                    if actual_branch != session.branch:
                        try:
                            await self.persist_lifecycle(
                                session,
                                branch=actual_branch,
                                base_branch=base_branch,
                                task_id="",
                                needs_switch=True,
                            )
                        except Exception as persist_error:
                            persist_detail = err_text(persist_error)
                            detail = (
                                f"{detail}; quarantine persistence failed: {persist_detail}"
                            )
                raise RuntimeError(
                    f"auto-switch failed: Git switch raised {detail}"
                ) from error
            if not result.get("ok"):
                detail = result.get("error") or "Git switch returned no error detail"
                if result.get("state") == "rollback_failed":
                    actual_branch = result.get("actual_branch") or session.branch or ""
                    try:
                        await self.persist_lifecycle(
                            session,
                            branch=actual_branch,
                            base_branch=base_branch,
                            task_id="",
                            needs_switch=True,
                        )
                    except Exception as persist_error:
                        session.branch = actual_branch
                        session.base_branch = base_branch
                        session.task_id = ""
                        session.needs_switch = True
                        persist_detail = err_text(persist_error)
                        detail = f"{detail}; quarantine persistence failed: {persist_detail}"
                raise RuntimeError(f"auto-switch failed: {detail}")

            switched_branch = result.get("branch") or new_branch
            try:
                await self.transition_lifecycle(
                    session,
                    branch=switched_branch,
                    base_branch=base_branch,
                    task_id="",
                    needs_switch=False,
                    owned_dirs=[],
                )
            except Exception as persist_error:
                first_detail = err_text(persist_error)
                try:
                    await self.persist_lifecycle(
                        session,
                        branch=switched_branch,
                        base_branch=base_branch,
                        task_id="",
                        needs_switch=True,
                    )
                except Exception as quarantine_error:
                    session.branch = switched_branch
                    session.base_branch = base_branch
                    session.task_id = ""
                    session.needs_switch = True
                    quarantine_detail = err_text(quarantine_error)
                    first_detail = (
                        f"{first_detail}; quarantine persistence failed: "
                        f"{quarantine_detail}"
                    )
                raise RuntimeError(
                    f"auto-switch failed: lifecycle persistence failed: {first_detail}"
                ) from persist_error

            logger.info(
                "auto-switch %s to %s before delivery", session.name, switched_branch,
            )

    async def send(
        self, session_id: str, message: str | InjectedMessage, *,
        provenance: MessageProvenance, _expected_generation: str | None = None, **send_options,
    ):
        session = self.sessions.get(session_id)
        if not session:
            raise KeyError(f"session not found: {session_id}")
        origin_key = send_options.pop("origin_key", None)
        explicit_chat_logged = bool(send_options.pop("chat_logged", False))
        if origin_key is None and provenance.ref and provenance.subtype in {
            "limit_wake", "restart_wake",
        }:
            origin_key = f"{provenance.subtype}:{session.id}:{provenance.ref}"

        def check_generation():
            if _expected_generation is None:
                return
            from app.restart_drain import _session_generation

            if _session_generation(session) != _expected_generation:
                from app.message_deliveries import TargetTaskChangedError

                raise TargetTaskChangedError("target task generation changed before delivery")

        async def deliver():
            from app.restart_drain import DrainingRefused, park_execution

            async with self.get_session_lock(session_id):
                if self.sessions.get(session_id) is not session:
                    raise TargetUnavailable("session_removed")
                check_generation()
                if provenance.subtype in {"restart", "restart_wake"}:
                    self._check_restart_target(session)
                ensure_hub_worker_allowed(session.model, **hub_worker_context(session))
                try:
                    await self._auto_switch_before_delivery(session)
                    check_generation()
                    return await session.send(message, provenance=provenance, **send_options)
                except DrainingRefused as refusal:
                    if (
                        send_options.get("delivery") is None
                        and not send_options.get("require_submit", False)
                    ):
                        check_generation()
                        return await park_execution(
                            session,
                            message,
                            provenance=provenance,
                            chat_logged=bool(refusal.chat_logged or explicit_chat_logged),
                            origin_key=origin_key,
                            message_kind=send_options.get("message_kind"),
                        )
                    raise

        delivery_task = asyncio.create_task(deliver())
        await _wait_owned_task(delivery_task)
        return delivery_task.result()

    async def send_initial_delivery(
        self, session_id: str, message: str, *, delivery,
        provenance: MessageProvenance,
    ) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            session = await self.ensure_loaded_by_id(session_id)
        if session is None:
            raise TargetUnavailable("session_removed")

        async def deliver() -> None:
            from app.restart_drain import admit_execution

            async with self.get_session_lock(session_id):
                if self.sessions.get(session_id) is not session:
                    raise TargetUnavailable("session_removed")
                require_target(get_session(session_id), check_paths=False)
                require_target(session)
                admit_execution(session, kind="new", manager=self)
                ensure_hub_worker_allowed(session.model, **hub_worker_context(session))
                await self._auto_switch_before_delivery(session)
                await session.send(
                    message, delivery=delivery, provenance=provenance,
                )

        delivery_task = asyncio.create_task(deliver())
        await _wait_owned_task(delivery_task)
        delivery_task.result()

    async def send_message_delivery(
        self, session_id: str, message: str, *, delivery, target_generation: str,
        provenance: MessageProvenance,
    ) -> None:
        """Send one accepted direct message under the normal target lock."""
        session = self.sessions.get(session_id)
        if session is None:
            session = await self.ensure_loaded_by_id(session_id)
        if not session:
            # A failed load of an otherwise valid target fails only this attempt.
            require_target(get_session(session_id))
            raise KeyError(f"session not found: {session_id}")

        def check_generation() -> None:
            current_generation = (
                f"session={session.id}|task={getattr(session, 'task_id', '')}|"
                f"branch={getattr(session, 'branch', '')}|"
                f"needs_switch={int(bool(getattr(session, 'needs_switch', False)))}"
            )
            if current_generation != target_generation:
                from app.message_deliveries import TargetTaskChangedError

                raise TargetTaskChangedError(
                    "target task generation changed before delivery"
                )

        async def deliver() -> None:
            from app.restart_drain import admit_execution

            async with self.get_session_lock(session_id):
                if self.sessions.get(session_id) is not session:
                    raise TargetUnavailable("session_removed")
                check_generation()
                # A live steer uses the connected backend's directory. A cold send
                # must validate the persisted paths before any worktree operations.
                backend = getattr(session, "_backend", None)
                steering = backend is not None and (
                    session.status == AgentStatus.RUNNING or getattr(session, "_compacting", False)
                )
                require_target(get_session(session_id), check_paths=not steering)
                if steering:
                    require_target(dict(status=session.status, cwd=getattr(backend, "cwd", None),
                                        worktree_path=getattr(session, "worktree_path", None)))
                else:
                    require_target(session)
                admit_execution(
                    session,
                    kind="substep" if getattr(session, "status", None) == AgentStatus.RUNNING else "new",
                    manager=self,
                )
                if provenance.subtype in {"telegram_project_channel", "telegram_project_owner"}:
                    from app.tg_project_channels import session_binding
                    from app.message_deliveries import TargetTaskChangedError

                    binding = session_binding(session.id, session.scope)
                    if binding is None or binding.revision != provenance.ref or not session.is_orchestrator:
                        raise TargetTaskChangedError("project Telegram binding revoked")

                from app.limit_wake import is_codex_wake_ref, validate_codex_wake

                if provenance.subtype == "limit_wake" and is_codex_wake_ref(provenance.ref):
                    validate_codex_wake(session, provenance.ref)
                ensure_hub_worker_allowed(session.model, **hub_worker_context(session))
                await self._auto_switch_before_delivery(session)
                check_generation()
                await session.send(
                    message, delivery=delivery, provenance=provenance,
                )

        delivery_task = asyncio.create_task(deliver())
        await _wait_owned_task(delivery_task)
        delivery_task.result()

    async def preflight_message_delivery(self, session_id: str) -> None:
        """Run the target's new-turn gate before accepting a direct receipt."""
        session = self.sessions.get(session_id)
        if session is None:
            row = get_session(session_id)
            session = self._hydrate_row(row) if row else None
        if session is None:
            raise KeyError(f"session not found: {session_id}")
        ensure_hub_worker_allowed(session.model, **hub_worker_context(session))
        await self._auto_switch_before_delivery(session)
        await session.preflight_delivery_admission()

    @staticmethod
    def lifecycle_quarantine(session) -> dict:
        """Project the delivery gate's derived quarantine state for every reader."""
        get = session.get if isinstance(session, dict) else lambda key, default="": getattr(
            session, key, default,
        )
        task_id = str(get("task_id", "") or "")
        if not bool(get("needs_switch", False)) or not task_id:
            return {}
        from app.tm import task_binding_requires_quarantine

        scope = str(get("scope", "") or "")
        session_id = str(get("id", "") or "")
        if not task_binding_requires_quarantine(scope, session_id, task_id):
            return {}
        name = str(get("name", "") or "")
        base_branch = str(get("base_branch", "") or "main")
        call = (
            f'switch_worker_branch(name="{name}", task_id="{task_id}", '
            f'from_ref="{base_branch}")'
        )
        return {
            "code": "LIFECYCLE_QUARANTINED",
            "task_id": task_id,
            "repair": {
                "tool": "switch_worker_branch",
                "arguments": {
                    "name": name,
                    "task_id": task_id,
                    "from_ref": base_branch,
                },
                "call": call,
            },
            "message": (
                f"worker lifecycle is quarantined for task #{task_id}; repair with "
                f"{call}. The call is idempotent when the binding is already healthy."
            ),
        }

    async def interrupt(self, session_id: str) -> None:
        session = self.sessions.get(session_id)
        if session:
            await session.interrupt()

    async def stop_worker(self, session_id: str) -> None:
        session = self.sessions.get(session_id)
        if session:
            await session.interrupt()

    async def commit_session_archive(
        self,
        session_id: str,
        *,
        project_id: str,
        archive_id: str,
        idempotency_key: str,
        retention: str,
    ) -> dict:
        """Commit structured history through the live AgentSession owner."""

        session = self.sessions.get(session_id)
        if session is None:
            session = await self.ensure_loaded_by_id(session_id)
        if session is None:
            raise KeyError(f"session not found: {session_id}")
        return await session.commit_archive(
            project_id=project_id,
            archive_id=archive_id,
            idempotency_key=idempotency_key,
            retention=retention,
        )

    async def _archive_missing_hub_thread_locally(
        self, session: AgentSession, session_id: str,
    ) -> bool:
        """Archive only the local card after an exact read proves its Hub thread is absent."""
        if session.backend_type != "hub" or not session.worktree_path:
            return False
        from app import hub_workspace as hw
        from app.backend_hub import hub_configured
        from app.hub_client import HubClient, HubError
        from app.db import bg_get_jobs

        async with self.get_session_lock(session_id):
            async with session._lifecycle_lock:
                row = get_session(session_id)
                if row is None:
                    raise hw.HubWorkspaceError("Hub local archive blocked: session record is missing")
                expected_keys = (
                    "name", "scope", "backend_type", "worktree_path", "branch",
                    "task_id", "status", "needs_switch",
                )
                expected = {key: row.get(key) for key in expected_keys}
                if (row.get("status") != AgentStatus.IDLE.value
                        or session.status != AgentStatus.IDLE
                        or session._compacting
                        or any(getattr(session, key, None) != row.get(key)
                               for key in ("name", "scope", "backend_type", "worktree_path",
                                           "branch", "task_id"))):
                    raise hw.HubWorkspaceError("Hub local archive blocked: session identity is not idle and stable")
                if self.sessions.get(session_id) not in (None, session):
                    raise hw.HubWorkspaceError("Hub local archive blocked: session owner changed")
                if bg_get_jobs(session_id=session_id, active_only=True):
                    raise hw.HubWorkspaceError("Hub local archive blocked: active background job")

                states = hw.states_for_worktree(session.worktree_path)
                active_states = [state for state in states if not state.archived]
                if not active_states:
                    return False
                if len(active_states) != 1:
                    raise hw.HubWorkspaceError("Hub local archive blocked: workspace generation is ambiguous")
                state = active_states[0]
                if not state.thread_id or not state.project_id or not state.remote_dir:
                    return False
                # This branch only archives the local card; it must preserve a latched
                # incident without inspecting or transferring any retained workspace file.
                if not state.file_policy_blocked:
                    state.assert_file_policy()
                if state.pending_sync:
                    raise hw.HubWorkspaceError("Hub local archive blocked: pending sync must recover first")
                if (os.path.realpath(state.worktree) != os.path.realpath(row["worktree_path"])):
                    raise hw.HubWorkspaceError("Hub local archive blocked: workspace owner changed")
                backend_state = getattr(getattr(session, "_backend", None), "_state", None)
                if backend_state is not None and backend_state.ws_id != state.ws_id:
                    raise hw.HubWorkspaceError("Hub local archive blocked: current workspace generation changed")
                before_state = json.dumps(state.__dict__, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":"))

                problem = hub_configured()
                if problem:
                    raise hw.HubWorkspaceError(problem)
                client = HubClient.from_env()
                missing = False
                async with client:
                    try:
                        result = await client.tool_call("t3_thread_read", {
                            "threadId": state.thread_id,
                            "view": "activity",
                            "afterPosition": 9007199254740991,
                            "limit": 1,
                            "runLimit": 1,
                        })
                    except HubError as exc:
                        if (exc.remote_code == "thread_not_found"
                                and exc.remote_resource_id == state.thread_id):
                            missing = True
                        else:
                            raise hw.HubWorkspaceError(
                                "Hub local archive blocked: exact read-only thread status unavailable"
                            ) from exc

                if not missing:
                    thread = result.get("thread") if isinstance(result, dict) else None
                    if (not isinstance(thread, dict)
                            or thread.get("threadId") != state.thread_id
                            or thread.get("projectId") != state.project_id):
                        raise hw.HubWorkspaceError("Hub local archive blocked: remote thread identity changed")
                    if result.get("items"):
                        raise hw.HubWorkspaceError("Hub local archive blocked: bounded read returned activity")
                    pending = thread.get("pendingRequestCount")
                    if type(pending) is not int or pending < 0:
                        raise hw.HubWorkspaceError("Hub archive blocked: pending request count is unavailable")
                    if pending:
                        raise hw.HubWorkspaceError("Hub archive blocked: thread has pending requests")
                    return False

                latest_row = get_session(session_id)
                latest_state = hw.WorkspaceState.load(state.ws_id)
                latest_active = [item for item in hw.states_for_worktree(session.worktree_path)
                                 if not item.archived]
                if (latest_row is None
                        or any(latest_row.get(key) != value for key, value in expected.items())
                        or len(latest_active) != 1
                        or latest_active[0].ws_id != state.ws_id
                        or latest_state is None
                        or json.dumps(latest_state.__dict__, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")) != before_state):
                    raise hw.HubWorkspaceError("Hub local archive blocked: session or workspace generation changed")
                if self.sessions.get(session_id) not in (None, session):
                    raise hw.HubWorkspaceError("Hub local archive blocked: session owner changed")
                if bg_get_jobs(session_id=session_id, active_only=True):
                    raise hw.HubWorkspaceError("Hub local archive blocked: active background job appeared")
                try:
                    archive_session(session_id, expected=expected,
                                    preserve_pending_deliveries=True)
                except SessionArchiveConflict as exc:
                    raise hw.HubWorkspaceError(
                        f"Hub local archive blocked: {exc}"
                    ) from exc
                from app import fan_barrier
                fan_barrier.on_child_killed(session.name)
                session.cancel_persistent_timer()
                session._cancel_precompact_timer("removed")
                self.sessions.pop(session_id, None)
                return True

    def _schedule_hub_orphan_cleanup(self) -> None:
        """Run idempotent orphaned Hub cleanup in the background without blocking close."""
        from app.backend_hub import cleanup_orphaned_hub_artifacts

        live_worktrees: set[str] = set()
        live_ws_ids: set[str] = set()
        for live in self.sessions.values():
            if live.worktree_path:
                live_worktrees.add(os.path.realpath(live.worktree_path))
            elif live.scope and live.backend_type == "hub":
                live_worktrees.add(os.path.realpath(live.scope))
            ws_id = getattr(getattr(live, "_backend", None), "session_id", None) or live.session_id
            if ws_id and str(ws_id).startswith("hub-"):
                live_ws_ids.add(str(ws_id))

        async def _run() -> None:
            try:
                report = await cleanup_orphaned_hub_artifacts(
                    live_worktrees=live_worktrees,
                    live_ws_ids=live_ws_ids,
                )
                if (report["projects_deleted"] or report["threads_archived"]
                        or report["dirs_removed"] or report["traces_scrubbed"] or report["errors"]):
                    logger.info("hub orphan janitor after close: %s", report)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("hub orphan janitor after close failed: %s", err_text(exc))

        try:
            task = asyncio.create_task(_run(), name="hub-orphan-janitor")
        except RuntimeError:
            return
        tasks = getattr(self, "_background_cleanup_tasks", None)
        if tasks is None:
            tasks = self._background_cleanup_tasks = set()
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def remove(self, session_id: str, *, force: bool = False) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            row = get_session(session_id)
            if row is None:
                return
            session = self._hydrate_row(row)
        if not force and await self._archive_missing_hub_thread_locally(session, session_id):
            return
        # Use the same lock as cold loading and submission through worktree removal.
        async with self.get_session_lock(session_id):
            session = self.sessions.get(session_id, session)
            await self._remove_locked(session, session_id, force=force)

    def _check_worktree_owner(self, session, session_id: str, expected: dict, *, force: bool) -> None:
        """Check both registries, including detached workers and sessions running inside the tree."""
        from app.db import _conn

        with _conn() as connection:
            owner = connection.execute(
                "SELECT name, scope, worktree_path, branch, cwd, is_orchestrator, "
                "spawn_repo_path, spawn_git_common_dir FROM sessions "
                "WHERE id=? AND status != 'archived'", (session_id,),
            ).fetchone()
            claims = connection.execute(
                "SELECT worktree_path, cwd, scope FROM sessions WHERE id<>? AND status != 'archived'",
                (session_id,),
            ).fetchall()
        if (owner is None or session.id != session_id
                or self.sessions.get(session_id, session) is not session
                or any(owner[key] != value for key, value in expected.items())
                or any(getattr(session, key) != expected[key]
                       for key in ("name", "scope", "worktree_path", "branch"))):
            raise WorktreeRemovalError("worker identity changed before worktree removal")
        # A pre-migration live worker may still carry only its validated in-memory
        # root. Never use that exception to repair a partial durable identity.
        live = (session._spawn_repo_path, session._spawn_git_common_dir)
        stored = (owner["spawn_repo_path"], owner["spawn_git_common_dir"])
        if (bool(stored[0]) != bool(stored[1])
                or live != stored and (any(stored) or live[1] or session is not self.sessions.get(session_id))):
            raise WorktreeRemovalError("worker repository changed before worktree removal")
        expected.update(spawn_repo_path=stored[0], spawn_git_common_dir=stored[1])
        target = Path(os.path.realpath(expected["worktree_path"]))
        if force and (owner["is_orchestrator"] or session.is_orchestrator
                      or not owner["name"] or owner["cwd"] != session.cwd
                      or Path(os.path.realpath(session.cwd)) != target
                      or (not expected["branch"] and target.exists())):
            raise WorktreeRemovalError("forced removal requires the worker's own checkout")
        claims.extend((other.worktree_path, other.cwd, other.scope)
                      for sid, other in self.sessions.items() if sid != session_id)
        for claim in claims:
            if any(path and Path(os.path.realpath(path)).is_relative_to(target) for path in claim):
                raise WorktreeRemovalError("another live session claims this worktree")

    async def _remove_locked(self, session, session_id: str, *, force: bool) -> None:
        expected = None
        if session.worktree_path:
            expected = {key: getattr(session, key) for key in ("name", "scope", "worktree_path", "branch")}
            self._check_worktree_owner(session, session_id, expected, force=force)
            spawn_repo = session._spawn_repo_path
            common_dir = expected["spawn_git_common_dir"]
            if spawn_repo and not expected["spawn_repo_path"]:  # legacy live owner only
                common_dir = str(Path(spawn_repo) / ".git")
            repo, verify_residue = await asyncio.to_thread(
                _removal_repo, expected["worktree_path"], expected["branch"], spawn_repo,
                expected["scope"], common_dir, force=force, session_id=session_id, name=expected["name"],
            )
        # For Hub workers, retained evidence or pre-archive refusal blocks close
        # (unless force=True); post-archive remote cleanup failures are logged
        # non-blockingly so DB archival still succeeds and the janitor retries later.
        hub_target = session.worktree_path
        if not hub_target and session.backend_type == "hub" and session.scope:
            other_live = [
                r for r in get_all_sessions(session.scope)
                if r.get("id") != session_id and r.get("backend_type") == "hub" and not r.get("worktree_path")
            ]
            if not other_live:
                hub_target = session.scope
        if hub_target:
            await _archive_hub_workspaces(
                hub_target,
                session.name,
                required=(session.backend_type == "hub" and not force),
                best_effort_remote_cleanup=(session.backend_type == "hub"),
            )
        from app.bg_jobs import bg_manager
        await bg_manager.cancel_by_session(session_id)
        # #219 T1b, AC-2: убитый ребёнок обязан породить ПОЛОЖИТЕЛЬНЫЙ терминальный
        # токен. Гейт на `fire_auto_report` его породить не может — тот выходит
        # раньше `on_idle` для `_manually_interrupted` (`session_turns.py:266`).
        # Без этого веер висит до дедлайна при уже известном исходе.
        _killed_name = session.name if session else (get_session(session_id) or {}).get("name")
        if _killed_name:
            from app import fan_barrier
            fan_barrier.on_child_killed(_killed_name)
        if session is not None:
            session._cancel_precompact_timer("removed")
        # Процесс CLI есть только у загруженной живой сессии; гасим его до удаления
        # worktree, в котором он работает. Гидрированная из БД сессия его не имеет.
        retired_backend = getattr(session, "_backend", None)
        if session is not None and session.loaded:
            await session._disconnect_backend()
        if expected is not None:
            # Hub cleanup and disconnect yield. Recheck before touching the captured path.
            self._check_worktree_owner(session, session_id, expected, force=force)
            if session._spawn_repo_path != spawn_repo:
                raise WorktreeRemovalError("worker repository changed during removal")
            options = {}
            if force or spawn_repo:
                options = dict(force=force, worker_name=expected["name"],
                               expected_branch=expected["branch"] or "")
            if verify_residue:
                def verify_owner() -> str | None:
                    head = verify_residue()
                    if head:
                        self._check_worktree_owner(session, session_id, expected.copy(), force=force)
                        if any(other.branch == expected["branch"] for sid, other in self.sessions.items()
                               if sid != session_id):
                            raise WorktreeRemovalError("another live session claims this branch")
                    return head

                options["verify_residue"] = verify_owner
            await asyncio.to_thread(remove_worktree, repo, expected["worktree_path"], **options)
        # Сессии больше нет — снять её имена из FD store (#230 T2). Иначе store дорастает до
        # `FileDescriptorStoreMax=256`, и новые агенты молча перестают быть защищёнными.
        if expected is None:
            archive_session(session_id)
        else:
            try:
                archive_session(session_id, expected=expected)
            except SessionArchiveConflict as error:
                raise WorktreeRemovalError(str(error)) from error
        if retired_backend is not None and getattr(session, "backend_type", "") == "antigravity":
            await retired_backend.release()
        elif getattr(session, "backend_type", "") == "antigravity" and session.session_id:
            from app.backend_antigravity import canonical_profile
            from app.antigravity_acp import cached_profile
            from app.hub_relay import direct_backend_type, relay_cli_spec
            profile_home = (
                Path(relay_cli_spec("antigravity")["relay_home"]).resolve()
                if direct_backend_type(getattr(session, "model", "") or "") == "antigravity"
                else canonical_profile(session.profile)
            )
            owner = cached_profile(profile_home)
            if owner is not None:
                await owner.release_session(session.session_id)
        session.cancel_persistent_timer()
        self.sessions.pop(session_id, None)
        self.drain.notify_settled()
        await asyncio.to_thread(self._cleanup_cli_home, session_id)
        if getattr(session, "backend_type", "") == "hub":
            self._schedule_hub_orphan_cleanup()

    async def remove_scope(self, scope: str, delete_tg_topics: bool = False) -> dict[str, dict]:
        """Убрать все сессии scope; с delete_tg_topics — и TG-топики его оркестраторов,
        чьи имена снимаются до удаления: после него их строк уже не найти."""
        live = [s for s in self.sessions.values() if s.scope == scope]
        # dict.fromkeys держит порядок и склеивает живую сессию с её же строкой в БД.
        orchestrators = dict.fromkeys(
            [s.name for s in live if s.is_orchestrator]
            + [row["name"] for row in get_all_sessions(scope) if row.get("is_orchestrator")]
        )
        for s in live:
            await self.remove(s.id)
        for row in get_all_sessions(scope):
            await self.remove(row["id"])
        if not (delete_tg_topics and orchestrators and self.tg_topics_remover):
            return {"tg": {}}
        return {"tg": await self.tg_topics_remover(list(orchestrators))}

    def _cleanup_cli_home(self, session_id: str) -> None:
        from app.backend_codex import _CODEX_HOME_ROOT, _SAFE_HOME_KEY

        try:
            # Never sweep this root: unknown IDs (including .locks and test homes)
            # are not ours to delete. Recheck the DB, not an earlier snapshot.
            row = get_session(session_id)
            if (row is None or row["status"] != "archived"
                    or session_id in self.sessions
                    or not _SAFE_HOME_KEY.fullmatch(session_id)):
                return
            shutil.rmtree(_CODEX_HOME_ROOT / session_id)
        except FileNotFoundError:
            logger.debug("CLI home already absent for session %s", session_id)
        except Exception:
            logger.warning("Could not clean CLI home for session %s", session_id, exc_info=True)

    def refresh_identity(self, session) -> str:
        """Пересобрать MCP-конфиг сессии под её ТЕКУЩИЕ имя и родителя.

        `WORKER_NAME`/`PARENT_NAME` попадают в env MCP-подпроцесса один раз — при его
        старте, — поэтому переименование обязано поднять подпроцесс заново. Конфиг
        обновляем СРАЗУ: любой следующий коннект строит бэкенд из `session.mcp_servers`,
        значит упавший ход, гибернация и рестарт чинятся сами. Живой бэкенд гасится не
        здесь, а на границе хода (`session.send`) — дисконнект внутри хода оборвал бы его.

        Незагруженной сессии не нужно ничего: её конфиг всё равно строится заново из
        строки БД при загрузке (`_load_from_db`). Это не поломка, чинить нечего.
        """
        if not session.loaded:
            return "not-loaded"
        session.mcp_servers = _make_mcp_config(
            session.name, session.scope, session.role,
            parent_name=session.parent_name, extra=session.mcp_servers_custom,
            session_id=session.id, pipeline=session.pipeline,
            disabled_tools=session.disabled_tools,
        )
        if session._backend is None:
            return "config-only"
        session._identity_stale = True
        return "restart-pending"

    async def change_orchestrator_scope(self, name: str, old_scope: str,
                                         new_scope: str, new_cwd: str) -> dict:
        """Move an idle, worker-free orchestrator to a new scope/cwd.

        Updates DB (db.change_scope), then rebuilds the runtime: kills the old MCP
        subprocess via _disconnect_backend(), swaps scope/cwd/mcp_servers, and lets
        the backend lazily reconnect on the next send() with the new ORCHESTRA_SCOPE.
        session_id is preserved → context survives.
        """
        old_scope = old_scope.rstrip("/")
        new_scope = new_scope.rstrip("/")
        new_cwd = new_cwd.rstrip("/")
        session = self.get_by_name(name, old_scope)
        # live-only: detached hydrate has no backend/MCP to rebuild
        if not session or not session.loaded:
            return {"error": f"orchestrator '{name}' not loaded in scope '{old_scope}'"}
        if not session.is_orchestrator:
            return {"error": f"'{name}' is not an orchestrator — scope change is orchestrator-only"}
        if not Path(new_cwd).is_dir():
            return {"error": f"new_cwd does not exist: {new_cwd}"}

        live_workers = self._live_workers_in_scope(old_scope)
        if live_workers:
            return {"error": f"cannot change scope: live workers in '{old_scope}' — "
                             f"merge+kill first: {', '.join(live_workers)}"}

        # Hold the session lifecycle lock so a concurrent send() cannot flip
        # the session IDLE→RUNNING between the idle check and the disconnect.
        # (send() only starts a fresh turn inside this same lock.)
        async with session._lifecycle_lock:
            if session.status.value == "running":
                return {"error": "cannot change scope while running — wait for idle"}
            if session.scope != old_scope:
                return {"error": "cannot change scope: session moved"}

            # Re-check under the lock right before the DB write to shrink the
            # worker-spawn TOCTOU window (a spawn could have landed since the
            # pre-lock scan). Full closure needs a scope-level spawn lock.
            live_workers = self._live_workers_in_scope(old_scope)
            if live_workers:
                return {"error": f"cannot change scope: live workers appeared in '{old_scope}' — "
                                 f"merge+kill first: {', '.join(live_workers)}"}

            from app.models import (
                claude_profile_for_model, enforce_scope_policy, ensure_claude_profile_admitted,
            )

            try:
                enforce_scope_policy(session.model, new_scope)
                if claude_profile_for_model(session.model) is not None:
                    spec = get_model_spec(session.model)
                    surface = getattr(session, "claude_profile_surface", None)
                    surfaces = (surface,) if surface in {"agents", "dashboard"} else ("agents", "dashboard")
                    for admitted_surface in surfaces:
                        ensure_claude_profile_admitted(spec, surface=admitted_surface, scope=new_scope)
            except ValueError as exc:
                return {"error": str(exc)}

            # Stop the backend (no new persists from this session) and drain any
            # in-flight _persist() BEFORE the transaction, so change_scope()'s
            # synchronous scope+cwd write is the last writer. Otherwise a stale
            # queued persist (snapshot cwd=/old) could land after the transaction
            # and clobber cwd, leaving scope=/new + cwd=/old on disk.
            await session._disconnect_backend()
            await session._drain_persist()

            from app.db import change_scope
            result = change_scope(session.id, old_scope, new_scope, new_cwd)
            if not result.get("ok"):
                return result

            session.scope = new_scope
            session.cwd = new_cwd
            # Migrate CLI session file so resume works in new cwd
            if session.session_id:
                self._migrate_cli_session(session.session_id, old_scope, new_scope)
            session.mcp_servers = _make_mcp_config(name, new_scope, session.role,
                                                   parent_name=session.parent_name,
                                                   extra=session.mcp_servers_custom,
                                                   session_id=session.id, pipeline=session.pipeline,
                                                   disabled_tools=session.disabled_tools)
            session._persist()
            if session._persist_task:
                await asyncio.gather(session._persist_task, return_exceptions=True)
        logger.info(f"Orchestrator '{name}' scope changed: {old_scope} → {new_scope}")
        return result

    @staticmethod
    def _migrate_cli_session(session_id: str, old_scope: str, new_scope: str) -> None:
        """Copy CLI session files from old project dir to new so resume works after scope change."""
        cli_base = Path.home() / ".claude" / "projects"
        old_dir = cli_base / enc_cli_dir(old_scope)
        new_dir = cli_base / enc_cli_dir(new_scope)
        if not old_dir.is_dir():
            return
        import shutil
        new_dir.mkdir(parents=True, exist_ok=True)
        for f in old_dir.glob(f"{session_id}*"):
            shutil.copy2(f, new_dir / f.name)
            logger.info(f"migrated CLI session file: {f.name} → {new_dir}")

    def _live_workers_in_scope(self, scope: str) -> list[str]:
        """Names of active (idle/running/waiting) workers in scope, from both the
        in-memory registry and the DB (catches unloaded-but-active worker rows).
        Deduplicated by session id."""
        seen_ids: set[str] = set()
        names: set[str] = set()
        # list() gives the worker thread a stable registry snapshot while the event loop may
        # add/remove sessions. Individual session fields are ordinary immutable/scalar reads.
        for s in list(self.sessions.values()):
            if (
                s.scope == scope
                and not s.is_orchestrator
                and s.status.value in ACTIVE_SESSION_STATUSES
            ):
                seen_ids.add(s.id)
                names.add(s.name)
        for row in get_all_sessions(scope):
            if row["id"] in seen_ids:
                continue
            if is_orchestrator_role(row.get("role", "worker")):
                continue
            if (row.get("status") or "") in ACTIVE_SESSION_STATUSES:
                names.add(row["name"])
        return sorted(names)

    def _live_children(self, parent_name: str, scope: str) -> list[str]:
        """Names of active (idle/running/waiting) children spawned by ``parent_name``
        in ``scope``, from both the in-memory registry and the DB (catches
        unloaded-but-active rows). Deduplicated by session id. Used to block
        killing a parent that still has live sub-workers (would orphan them)."""
        if not parent_name:
            return []
        seen_ids: set[str] = set()
        names: set[str] = set()
        for s in self.sessions.values():
            if (
                s.scope == scope
                and s.parent_name == parent_name
                and s.status.value in ACTIVE_SESSION_STATUSES
            ):
                seen_ids.add(s.id)
                names.add(s.name)
        for row in get_all_sessions(scope):
            if row["id"] in seen_ids:
                continue
            if (row.get("parent_name") or "") != parent_name:
                continue
            if (row.get("status") or "") in ACTIVE_SESSION_STATUSES:
                names.add(row["name"])
        return sorted(names)

    # ── Lookups ──

    def get(self, session_id: str) -> Optional[AgentSession]:
        return self.sessions.get(session_id)

    def get_by_name(self, name: str, scope: str) -> AgentSession | None:
        """Live session from registry, or detached hydrate from DB. Never a dict."""
        scope = scope.rstrip("/")
        for s in self.sessions.values():
            if s.name == name and s.scope == scope:
                return s
        db_row = get_session_by_name(name, scope)
        return self._hydrate_row(db_row) if db_row else None

    @staticmethod
    def _hydrate_row(row: dict) -> AgentSession:
        """DB row → detached AgentSession (loaded=False). Data only: no start(),
        no prompt assembly, no git — unlike the heavy resume path (_resume_session)."""
        try:
            status = AgentStatus(row.get("status") or "idle")
        except ValueError:
            status = AgentStatus.IDLE
        s = AgentSession(
            id=row["id"], name=row["name"], scope=row["scope"],
            cwd=row.get("cwd") or row["scope"],
            model=row.get("model") or "",
            claude_profile_surface=row.get("claude_profile_surface"),
            system_prompt=row.get("system_prompt") or "",
            prompt_overlay=row.get("prompt_overlay"),
            status=status,
            session_id=row.get("session_id"),
            cost_usd=row.get("cost_usd") or 0.0,
            cost_usd_cached=row.get("cost_usd_cached") or 0.0,
            _context_cost=row.get("context_cost") or 0.0,
            worktree_path=row.get("worktree_path"),
            _spawn_repo_path=row.get("spawn_repo_path", ""),
            _spawn_git_common_dir=row.get("spawn_git_common_dir", ""),
            branch=row.get("branch"),
            base_branch=row.get("base_branch") or "",
            created_at=datetime.fromisoformat(row["created_at"]) if row.get("created_at") else datetime.now(timezone.utc),
            role=row.get("role") or "worker",
            parent_id=row.get("parent_id") or "",
            parent_name=row.get("parent_name") or "",
            pipeline=row.get("pipeline") or "",
            profile=row.get("profile") or "",
            backend_type=runtime_for_record(row),
            runtime_handoff=row.get("runtime_handoff") or "",
            history_import_source=row.get("history_import_source") or None,
            last_summary=row.get("last_summary") or "",
            task_id=row.get("task_id") or "",
            description=row.get("description") or "",
            disabled_tools=parse_disabled_tools(row.get("disabled_tools")),
            owned_dirs=parse_owned_dirs(row.get("owned_dirs")),
            tg_topic=bool(row.get("tg_topic") or 0),
            effort=row.get("effort") or None,
            effort_pinned=bool(row.get("effort_pinned")),
            persistent_deadline_at=row.get("persistent_deadline_at"),
            codex_speed="fast" if row.get("codex_speed") == "fast" else "standard",
            loaded=False,
            db_row={key: value for key, value in row.items() if key not in _SPAWN_COLUMNS},
        )
        if row.get("is_orchestrator") is not None:
            s.is_orchestrator = bool(row.get("is_orchestrator"))
        s._last_cost = (
            float(row.get("provider_cost_baseline_usd") or 0.0)
            if s.session_id else 0.0
        )
        raw_hist = row.get("session_id_history") or "[]"
        try:
            s.session_id_history = json.loads(raw_hist) if isinstance(raw_hist, str) else raw_hist
        except (json.JSONDecodeError, TypeError):
            s.session_id_history = []
        s.needs_switch = bool(row.get("needs_switch") or 0)
        s.progress_pct = row.get("progress_pct") or 0
        s.progress_status = row.get("progress_status") or ""
        s.total_turns = row.get("total_turns") or 0
        s.total_input_tokens = row.get("total_input_tokens") or 0
        s.total_output_tokens = row.get("total_output_tokens") or 0
        s.total_cache_read_tokens = row.get("total_cache_read_tokens") or 0
        s.total_cache_create_tokens = row.get("total_cache_create_tokens") or 0
        s.total_tool_calls = row.get("total_tool_calls") or 0
        s._last_context = {
            "percentage": row.get("context_pct", 0) or 0,
            "total_tokens": row.get("context_tokens", 0) or 0,
            "max_tokens": 0,
        }
        return s

    _UPDATABLE_FIELDS = frozenset({"description", "system_prompt", "tg_topic"})

    def update_session_fields(self, name: str, scope: str, **fields) -> AgentSession | None:
        """Update simple session fields atomically for the caller.
        Live session → setattr + _persist(); detached → direct DB UPDATE."""
        unknown = set(fields) - self._UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"non-updatable fields: {sorted(unknown)}")
        found = self.get_by_name(name, scope)
        if not found:
            return None
        if found.loaded:
            for k, v in fields.items():
                setattr(found, k, v)
            if "system_prompt" in fields:
                # The endpoint replaces the complete assembled prompt, so no older
                # separated overlay may override it on the next reload.
                found.prompt_overlay = None
                found._current_prompt = fields["system_prompt"]
            found._persist()
        else:
            from app.db import _conn
            db_fields = dict(fields)
            if "system_prompt" in fields:
                db_fields["prompt_overlay"] = None
            sets = ", ".join(f"{k}=?" for k in db_fields)
            vals = [int(v) if isinstance(v, bool) else v for v in db_fields.values()]
            with _conn() as c:
                cur = c.execute(
                    f"UPDATE sessions SET {sets} WHERE id=?", (*vals, found.id),
                )
                if cur.rowcount == 0:
                    # Молчаливый ноль здесь означал бы, что поля «сохранены» только
                    # в памяти вызывающего, а в БД их нет (#54).
                    logger.warning(
                        "UPDATE sessions changed 0 rows: fields %s for id=%r not persisted",
                        list(fields), found.id,
                    )
        return found

    async def persist_lifecycle(
        self,
        session: AgentSession,
        *,
        branch: str,
        base_branch: str,
        task_id: str,
        needs_switch: bool,
    ) -> None:
        """Persist one Git lifecycle snapshot for loaded or detached sessions."""
        previous = (session.branch, session.task_id)
        self._check_stale_hub_workspace(session, branch, task_id)
        if session.loaded:
            await session._drain_persist()
        session.branch = branch
        session.base_branch = base_branch
        session.task_id = task_id
        session.needs_switch = needs_switch
        updated = await asyncio.to_thread(
            update_session_lifecycle,
            session.id,
            branch=branch,
            base_branch=base_branch,
            task_id=task_id,
            needs_switch=needs_switch,
        )
        if not updated:
            raise RuntimeError(f"cannot persist lifecycle for session {session.id}")
        if session.db_row is not None:
            session.db_row.update(
                branch=branch,
                base_branch=base_branch,
                task_id=task_id,
                needs_switch=int(needs_switch),
            )
        await self._archive_stale_hub_workspace(session, previous)

    @staticmethod
    def _check_stale_hub_workspace(session: AgentSession, branch: str, task_id: str) -> None:
        if (getattr(session, "backend_type", "") != "hub"
                or (session.branch, session.task_id) == (branch, task_id)
                or session.status == AgentStatus.RUNNING):
            return
        from app.hub_workspace import assert_archive_ready, states_for_worktree

        worktree = getattr(session, "worktree_path", "")
        if worktree:
            for state in states_for_worktree(worktree):
                assert_archive_ready(state)

    @staticmethod
    async def _archive_stale_hub_workspace(session: AgentSession, previous: tuple[str, str]) -> None:
        """Close the prior branch/task generation while retaining its Hub history.
        The project's persistent warm copy is separate and remains untouched."""
        if (session.branch, session.task_id) == previous or session.status == AgentStatus.RUNNING:
            return
        worktree = getattr(session, "worktree_path", "")
        if worktree:
            await _archive_hub_workspaces(worktree, session.name,
                                          required=getattr(session, "backend_type", "") == "hub")

    async def transition_lifecycle(
        self,
        session: AgentSession,
        *,
        branch: str,
        base_branch: str,
        task_id: str,
        needs_switch: bool,
        owned_dirs: list[str] | None = None,
    ) -> None:
        """Atomically publish a successful branch/task transition.

        Git is deliberately completed by the caller first. Until this DB transaction
        succeeds, the in-memory and durable lifecycle remain untouched. ``owned_dirs``
        is ``None`` for same-task continuation and a list (including ``[]``) for a new
        task, which also replaces the ownership prompt.
        """
        # A few lifecycle callers use lightweight detached doubles in tests and
        # integrations. They have no full session snapshot; retain the old lifecycle
        # seam for those data-only objects while real AgentSession transitions use one
        # complete save_session transaction below.
        if not hasattr(session, "_to_db_dict"):
            await self.persist_lifecycle(
                session,
                branch=branch,
                base_branch=base_branch,
                task_id=task_id,
                needs_switch=needs_switch,
            )
            return
        previous = (session.branch, session.task_id)
        self._check_stale_hub_workspace(session, branch, task_id)
        if session.loaded:
            await session._drain_persist()
        snapshot = session._to_db_dict()
        snapshot.update(
            branch=branch,
            base_branch=base_branch,
            task_id=task_id,
            needs_switch=int(needs_switch),
        )
        new_prompt = None
        new_overlay = session.prompt_overlay
        normalized = None
        if owned_dirs is not None:
            normalized = parse_owned_dirs(owned_dirs)
            new_prompt, new_overlay = self._transition_prompt(session, normalized)
            snapshot.update(
                owned_dirs=json.dumps(normalized) if normalized else "",
                system_prompt=new_prompt,
                prompt_overlay=new_overlay,
            )
        await asyncio.to_thread(save_session, snapshot)

        session.branch = branch
        session.base_branch = base_branch
        session.task_id = task_id
        session.needs_switch = needs_switch
        if normalized is not None:
            session.owned_dirs = normalized
            session.system_prompt = new_prompt or ""
            session.prompt_overlay = new_overlay
            session._current_prompt = new_prompt or ""
            # The next turn must deliver the new ownership prompt at the idle boundary.
            session._prompt_injected = False
        if session.db_row is not None:
            session.db_row.update(
                branch=branch,
                base_branch=base_branch,
                task_id=task_id,
                needs_switch=int(needs_switch),
            )
            if normalized is not None:
                session.db_row.update(
                    owned_dirs=json.dumps(normalized) if normalized else "",
                    system_prompt=new_prompt or "",
                    prompt_overlay=new_overlay,
                )
        await self._archive_stale_hub_workspace(session, previous)

    def _scope_ownership_lock(self, scope: str) -> asyncio.Lock:
        """One ownership critical section per scope — overlap is a scope-wide invariant."""
        key = (scope or "").rstrip("/")
        if key not in self._scope_ownership_locks:
            self._scope_ownership_locks[key] = asyncio.Lock()
        return self._scope_ownership_locks[key]

    @staticmethod
    def _persist_owned_dirs_only(
        session_id: str, stored_dirs: str, system_prompt: str, prompt_overlay: str | None,
    ) -> None:
        from app.db import _conn

        with _conn() as connection:
            cursor = connection.execute(
                "UPDATE sessions SET owned_dirs=?, system_prompt=?, prompt_overlay=? "
                "WHERE id=?",
                (stored_dirs, system_prompt, prompt_overlay, session_id),
            )
            if cursor.rowcount == 0:
                # Silence here would mean "ownership changed" while the DB still holds the
                # old boundary — the exact failure this task exists to remove (#54).
                raise ValueError(
                    f"ownership update changed 0 rows for session id={session_id!r}"
                )

    async def apply_owned_dirs(
        self, session: AgentSession, owned_dirs: list[str],
    ) -> list[str]:
        """Replace ownership without touching the branch or the task.

        Both owners move together — the ``owned_dirs`` column and the ownership
        block inside the stored prompt — because a column-only write leaves the
        worker reading its previous directories. An empty list clears ownership.
        The caller checks the status: rewriting the prompt of a running turn would
        change the contract under a worker that is already editing files.
        """
        # Validation reads every live worker of this scope, so validate+write must be one
        # critical section: two concurrent calls for DIFFERENT workers each lock only their
        # own session, both pass against the pre-write state, and both commit the same
        # directory. (The same race still exists on the older spawn/switch paths — those
        # take only a per-name lock — and closing it there is a separate change.)
        async with self._scope_ownership_lock(session.scope):
            normalized = self.validate_owned_dirs_transition(session, owned_dirs)
            if session.loaded:
                await session._drain_persist()
            new_prompt, new_overlay = self._transition_prompt(session, normalized)
            stored_dirs = json.dumps(normalized) if normalized else ""

            async def _commit() -> None:
                """Persist and publish as one step that a cancelled request cannot split.

                A client disconnect between the DB write and the in-memory publication
                would leave SQLite holding the new boundary while the live worker keeps
                the old one — and release the locks that were supposed to protect exactly
                that gap.
                """
                if session.loaded:
                    snapshot = session._to_db_dict()
                    snapshot.update(
                        owned_dirs=stored_dirs,
                        system_prompt=new_prompt,
                        prompt_overlay=new_overlay,
                    )
                    await asyncio.to_thread(save_session, snapshot)
                else:
                    # A detached session is hydrated from a partial row: `_hydrate_row`
                    # never fills `color` or `template_hash`, so persisting its full
                    # `_to_db_dict()` snapshot blanks those columns for a worker nobody
                    # asked to change.
                    await asyncio.to_thread(
                        self._persist_owned_dirs_only,
                        session.id, stored_dirs, new_prompt, new_overlay,
                    )
                session.owned_dirs = normalized
                session.system_prompt = new_prompt
                session.prompt_overlay = new_overlay
                session._current_prompt = new_prompt
                # The next turn must deliver the new ownership prompt at the idle boundary.
                session._prompt_injected = False
                if session.db_row is not None:
                    session.db_row.update(
                        owned_dirs=stored_dirs,
                        system_prompt=new_prompt,
                        prompt_overlay=new_overlay,
                    )

            # A single `shield` is not enough on two counts: the caller would leave this
            # block and release the scope, lifecycle and session locks while the write is
            # still in flight, and a SECOND cancellation penetrates a plain `await commit`
            # — cancelling the `to_thread` future while the SQLite thread keeps going and
            # commits, leaving the DB ahead of the live session. `_wait_owned_task`
            # absorbs repeated cancellation and returns it to re-raise afterwards.
            commit = asyncio.create_task(_commit())
            cancellation = await _wait_owned_task(commit)
            commit.result()
            if cancellation is not None:
                raise cancellation
        return normalized

    def _resolve_role(self, name: str, scope: str) -> str | None:
        for s in self.sessions.values():
            if s.name == name and s.scope == scope:
                return s.role
        row = get_session_by_name(name, scope)
        return row.get("role") if row else None

    def _resolve_pipeline(self, name: str, scope: str) -> str:
        """Пайплайн сессии ``name`` (для наследования детьми). '' если не найдена."""
        for s in self.sessions.values():
            if s.name == name and s.scope == scope:
                return s.pipeline or ""
        row = get_session_by_name(name, scope)
        return (row.get("pipeline") or "") if row else ""

    def _resolve_profile(self, name: str, scope: str) -> str:
        """Профиль Claude сессии ``name`` (для наследования детьми). '' если не найдена."""
        for s in self.sessions.values():
            if s.name == name and s.scope == scope:
                return s.profile or ""
        row = get_session_by_name(name, scope)
        return (row.get("profile") or "") if row else ""

    def _resolve_base_branch(self, base_branch: str, pipeline: str, role: str,
                             parent_name: str, scope: str, repo_path: str) -> str:
        """Резолв базовой ветки worktree по стратегии манифеста (DESIGN §10, B3).

        Explicit base wins. ``strategy=parent`` uses the parent's actual branch;
        ``strategy=main`` and missing parents use the repository's verifiable mainline.
        """
        if base_branch:
            return resolve_git_base_branch(repo_path, base_branch)
        try:
            rr = get_role(pipeline, role)
        except FileNotFoundError:
            rr = None
        if rr is None or rr.base_branch_strategy == "main":
            return resolve_git_base_branch(repo_path)
        parent_branch = ""
        parent_dir = ""
        if parent_name:
            ps = self.get_by_name(parent_name, scope)
            if ps is not None:
                parent_branch = ps.branch or ""
                parent_dir = ps.worktree_path or ps.cwd or ""
        if not parent_branch:
            logger.warning(
                "base_branch_strategy=parent, но у родителя '%s' нет ветки — "
                "resolving repository mainline",
                parent_name)
            return resolve_git_base_branch(repo_path)
        try:
            return resolve_git_base_branch(repo_path, parent_branch)
        except ValueError:
            # Ветка родителя может жить в ДРУГОМ репозитории: в одном scope их бывает
            # несколько (у seedon `site/` и `infra/` — свои git root'ы со своими origin).
            # «Ответвись от родителя» через границу репозитория не значит ничего — там
            # другая история. Берём mainline репозитория РЕБЁНКА, но громко: молчаливая
            # подмена базы хуже отказа. Если репозиторий ТОТ ЖЕ, отсутствие ветки —
            # настоящая ошибка, и она летит дальше (#69).
            if parent_dir and _crosses_repo_boundary(parent_dir, repo_path):
                logger.warning(
                    "base_branch_strategy=parent: ветка '%s' родителя '%s' живёт в другом "
                    "репозитории (%s), воркер спавнится в %s — база взята из mainline его "
                    "репозитория",
                    parent_branch, parent_name, parent_dir, repo_path)
                return resolve_git_base_branch(repo_path)
            raise

    @staticmethod
    def _role_is_orchestrator(pipeline: str, role: str) -> bool:
        """R1: is_orchestrator из kind манифеста; fallback на frozenset апстрима.

        Манифеста нет (FileNotFoundError) или роли нет в нём → ``is_orchestrator_role``.
        """
        try:
            rr = get_role(pipeline, role)
        except FileNotFoundError:
            rr = None
        if rr is not None:
            return rr.is_orchestrator
        return is_orchestrator_role(role)

    async def ensure_loaded(self, name: str, scope: str) -> Optional[AgentSession]:
        scope = scope.rstrip("/")
        for s in self.sessions.values():
            if s.name == name and s.scope == scope:
                return s
        db_row = get_session_by_name(name, scope)
        if not db_row:
            return None
        return await self._ensure_loaded_row(db_row)

    async def ensure_loaded_by_id(self, session_id: str) -> Optional[AgentSession]:
        """Загрузить сессию по НЕИЗМЕНЯЕМОМУ id.

        Имя меняется `rename_worker` и может быть занято другим агентом, поэтому всё, что
        сохранило ссылку РАНЬШЕ (bg-джобы), обязано будить по id, а не по имени.
        """
        session = self.sessions.get(session_id)
        if session:
            return session
        db_row = get_session(session_id)
        if not db_row or db_row.get("status") == "archived":
            return None
        return await self._ensure_loaded_row(db_row)

    async def ensure_loaded_any(self, name: str) -> Optional[AgentSession]:
        for s in self.sessions.values():
            if s.name == name:
                return s
        for row in get_all_sessions():
            if row["name"] == name:
                return await self._ensure_loaded_row(row)
        return None

    async def _ensure_loaded_row(self, db_row: dict) -> AgentSession:
        session_id = db_row["id"]
        session = self.sessions.get(session_id)
        if session is not None:
            return session
        async with self.get_session_lock(session_id):
            session = self.sessions.get(session_id)
            if session is not None:
                return session
            # Re-read under the lock: `db_row` was fetched by the caller BEFORE the lock,
            # and a writer holding it meanwhile (ownership, prompt, model) has already
            # committed. Hydrating the captured row would publish a live session that
            # silently disagrees with SQLite — for ownership that means a worker running
            # under a boundary the database says it no longer has.
            current = get_session(session_id) or get_session_by_name(db_row["name"], db_row["scope"])
            if not current or current["id"] != session_id or current.get("status") == "archived":
                raise TargetUnavailable("session_removed")
            session = await self._load_from_db(current)
            self.sessions[session.id] = session
            self._arm_persistent_deadline(session)
            return session

    def assemble_prompt(
        self, *, pipeline: str, role: str, scope: str, is_orch: bool, name: str,
        owned_dirs, branch: str, stored_overlay: str | None, old_prompt: str,
        repository_path: str = "", parent_name: str | None = None,
        allow_missing_layout: bool = False,
        allow_overlay_context: bool = False,
        _resume_cwd: str = "",
    ) -> tuple[str, str | None]:
        """Собрать системный промпт из файлов ролей — один владелец на двух вызывающих.

        Зовётся из `_load_from_db` (восстановление сессии при старте) и из переинжекта
        в `session.py`: без второго вызывающего правка `.orchestra/pipelines/**` доезжала до живого
        агента только рестартом (#220 T1, медиана задержки выката 3.3 ч).

        Возвращает (собранный промпт, восстановленный overlay). `overlay is None` на
        выходе означает полную замену промпта оператором — у неё нет границы
        компонентов, и пересобирать её нельзя.
        """
        if allow_overlay_context:
            current_base = ROLE_SYSTEM_PROMPT(
                pipeline, role, scope, allow_overlay_context=True,
            )
        else:
            current_base = ROLE_SYSTEM_PROMPT(pipeline, role, scope)
        if not is_orch:
            current_base = safe_format_prompt(
                current_base,
                worker_name=name, orchestrator_name=parent_name or "orchestrator",
                scope=scope, branch=branch,
            )
        if stored_overlay is None:
            old_without_memory = worker_templates.strip_index_block(
                temp_rules.strip_block(strip_worker_memory(old_prompt))
            )
            if not old_without_memory:
                prompt_overlay = self._ownership_prompt(parse_owned_dirs(owned_dirs))
                prompt_without_memory = current_base + prompt_overlay
            elif old_without_memory.startswith(current_base):
                prompt_overlay = old_without_memory[len(current_base):]
                prompt_without_memory = current_base + prompt_overlay
            elif (
                "<role>" in old_without_memory
                and "</role>" in old_without_memory
                and (
                    ("<knowledge>" in old_without_memory and "</knowledge>" in old_without_memory)
                )
            ):
                # Pre-overlay pipeline prompts are identifiable by their complete platform
                # envelopes. They are not operator overrides: rebuild the current base while
                # retaining the separately stored directory-ownership contract. A free-form full
                # prompt has no such boundary and remains byte-preserved in the branch below.
                prompt_overlay = self._ownership_prompt(parse_owned_dirs(owned_dirs))
                prompt_without_memory = current_base + prompt_overlay
            else:
                # A legacy/full-prompt override has no component boundary to recover.
                # Preserve it byte-for-byte instead of guessing and dropping authority.
                prompt_overlay = None
                prompt_without_memory = old_without_memory
        else:
            prompt_overlay = safe_format_prompt(
                strip_worker_memory(stored_overlay), worker_name=name,
                orchestrator_name=parent_name or "orchestrator", scope=scope, branch=branch,
            )
            prompt_without_memory = current_base + prompt_overlay
        if prompt_overlay is not None:
            areas = parse_owned_dirs(owned_dirs)
            prompt_overlay, _ = replace_ownership_block(prompt_overlay, areas, areas)
            prompt_without_memory = current_base + prompt_overlay
        refreshed = refresh_worker_memory(
            prompt_without_memory, name, role, scope, repository_path,
            allow_absent_project=True,
            allow_missing_layout=allow_missing_layout,
            _resume_cwd=_resume_cwd,
        )
        refreshed = worker_templates.with_index_block(
            refreshed,
            scope=scope,
            pipeline=pipeline,
            role=role,
            is_orchestrator=is_orch,
            allow_overlay_context=allow_overlay_context,
        )
        # Last on purpose: the volatile block must not invalidate the cached stable prefix.
        return temp_rules.with_block(
            refreshed, role=role, is_orch=is_orch, scope=scope, name=name), prompt_overlay

    async def _load_from_db(
        self,
        db_row: dict,
        *,
        recovery_handoff: dict | None = None,
    ) -> AgentSession:
        # Every loader funnels through this method, including lazy name/id lookup.
        # Recovery ownership therefore cannot depend on startup auto-resume selecting
        # the row (sessions with a NULL native id are intentionally absent there).
        if recovery_handoff is None:
            recovery_handoff = get_latest_runtime_handoff_for_session(db_row["id"])
        role = db_row.get("role") or ("orchestrator" if db_row.get("is_orchestrator") else "worker")
        # Old rows (migrated) store pipeline='' → normalize to DEFAULT_PIPELINE.
        # Without this, ROLE_SYSTEM_PROMPT('') now fails loud (legacy fallback removed)
        # and resume/load of pre-pipeline sessions would break.
        # Нормализованное значение обязано доехать и до самой сессии (см. AgentSession
        # ниже): пока в объект клался сырой db_row, промпт брал 'default', а
        # _refresh_skills — '', падал на «pipeline name is empty», и корневой
        # оркестратор оставался без ВСЕХ скиллов своей роли (#167).
        pipeline = db_row.get("pipeline") or DEFAULT_PIPELINE
        # R1: is_orch из манифеста пайплайна (kind) при наличии; иначе хранимая
        # колонка is_orchestrator (денормализована при спавне); иначе frozenset.
        is_orch = self._role_is_orchestrator(pipeline, role)
        try:
            if get_role(pipeline, role) is None:
                is_orch = bool(db_row.get("is_orchestrator")) or is_orchestrator_role(role)
        except FileNotFoundError:
            is_orch = bool(db_row.get("is_orchestrator")) or is_orchestrator_role(role)
        old_prompt = db_row.get("system_prompt", "")
        cwd = db_row.get("cwd") or db_row["scope"]
        # A deleted worktree must never silently become a turn in its parent.
        require_target(db_row)
        stored_model = db_row["model"]
        model = (
            stored_model if stored_model in COMPAT_MODEL_SPECS
            else resolve_model(stored_model)
        )
        expected_bt = execution_backend_for_model(model)
        stored_bt = db_row.get("backend_type") or expected_bt
        relay_runtime_changed = model.startswith("hub-") and stored_bt != expected_bt
        if stored_bt != expected_bt:
            logger.warning(f"backend mismatch for {db_row['name']}: stored={stored_bt}, model implies={expected_bt}. Using {expected_bt}.")
            stored_bt = expected_bt
        db_branch = db_row.get("branch")
        db_task_id = db_row.get("task_id") or ""
        wt_path = db_row.get("worktree_path")
        if wt_path:
            try:
                env = bounded_git_env(wt_path)
                actual = await asyncio.to_thread(
                    subprocess.run,
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=wt_path, env=env, capture_output=True, text=True,
                )
                if actual.returncode:
                    raise WorktreeRemovalError(actual.stderr.strip())
                # The marker may have changed while the branch probe was running.
                bounded_git_env(wt_path)
            except (WorktreeRemovalError, OSError) as error:
                from app.orchestra_layout import LAYOUT_FILE, LayoutMigrationError

                # Preserve the local layout error without probing or migrating a parent.
                root = Path(wt_path).absolute()
                if (root.is_dir() and root.resolve() == root
                        and not (root / ".orchestra").is_symlink()
                        and not (root / LAYOUT_FILE).is_file()
                        and private_folder.has_worker_memory_project_state(root)):
                    raise LayoutMigrationError(
                        "ORCHESTRA_LAYOUT_MISSING", root, ".orchestra/layout.json is missing",
                        resolve_base=False,
                    ) from error
                raise TargetUnavailable("worktree_missing") from error
            actual_branch = actual.stdout.strip()
            if actual_branch != db_branch:
                db_branch = actual_branch
                m = _TASK_BRANCH_RE.match(actual_branch)
                db_task_id = next(group for group in m.groups() if group) if m else ""
        else:
            await asyncio.to_thread(private_folder.ensure_main_private, cwd)

        current_prompt, prompt_overlay = self.assemble_prompt(
            pipeline=pipeline, role=role, scope=db_row["scope"], is_orch=is_orch,
            name=db_row["name"], owned_dirs=db_row.get("owned_dirs"),
            branch=db_row.get("branch") or db_row.get("base_branch") or "",
            stored_overlay=db_row.get("prompt_overlay"), old_prompt=old_prompt,
            repository_path=wt_path or "",
            _resume_cwd=cwd,
            parent_name=db_row.get("parent_name") or None,
        )

        custom_mcp = _parse_custom_mcp(db_row.get("mcp_servers_custom"))
        session = AgentSession(
            id=db_row["id"], name=db_row["name"], scope=db_row["scope"], cwd=cwd,
            model=model, model_reason=db_row.get("model_reason", ""), system_prompt=current_prompt,
            claude_profile_surface=db_row.get("claude_profile_surface"),
            prompt_overlay=prompt_overlay,
            session_id=db_row.get("session_id"), cost_usd=db_row.get("cost_usd", 0),
            cost_usd_cached=db_row.get("cost_usd_cached", 0),
            _context_cost=db_row.get("context_cost", 0),
            worktree_path=wt_path, branch=db_branch,
            _spawn_repo_path=db_row.get("spawn_repo_path", ""),
            _spawn_git_common_dir=db_row.get("spawn_git_common_dir", ""),
            base_branch=db_row.get("base_branch") or "",
            created_at=datetime.fromisoformat(db_row["created_at"]) if db_row.get("created_at") else datetime.now(timezone.utc),
            role=role,
            parent_id=db_row.get("parent_id", ""),
            parent_name=db_row.get("parent_name", ""),
            pipeline=pipeline,
            profile=db_row.get("profile", ""),
            color="" if is_orch else (
                db_row.get("color") or self._pick_color(db_row["scope"])
            ),
            mcp_servers=_make_mcp_config(db_row["name"], db_row["scope"], role,
                                         parent_name=db_row.get("parent_name", ""),
                                         extra=custom_mcp, session_id=db_row["id"], pipeline=pipeline,
                                         disabled_tools=parse_disabled_tools(db_row.get("disabled_tools"))),
            disabled_tools=parse_disabled_tools(db_row.get("disabled_tools")),
            mcp_servers_custom=custom_mcp,
            backend_type=stored_bt, effort=db_row.get("effort") or None,
            effort_pinned=bool(db_row.get("effort_pinned")),
            persistent_deadline_at=db_row.get("persistent_deadline_at"),
            codex_speed="fast" if db_row.get("codex_speed") == "fast" else "standard",
            runtime_handoff=db_row.get("runtime_handoff") or "",
            history_import_source=db_row.get("history_import_source") or None,
            last_summary=db_row.get("last_summary") or "",
            task_id=db_task_id,
            description=db_row.get("description", ""),
            owned_dirs=parse_owned_dirs(db_row.get("owned_dirs")),
            tg_topic=bool(db_row.get("tg_topic", 0)),
        )
        session.total_turns = db_row.get("total_turns") or 0
        session.total_input_tokens = db_row.get("total_input_tokens") or 0
        session.total_output_tokens = db_row.get("total_output_tokens") or 0
        session.total_cache_read_tokens = db_row.get("total_cache_read_tokens") or 0
        session.total_cache_create_tokens = db_row.get("total_cache_create_tokens") or 0
        session.total_tool_calls = db_row.get("total_tool_calls") or 0
        session._last_cost = (
            float(db_row.get("provider_cost_baseline_usd") or 0.0)
            if session.session_id else 0.0
        )
        session.is_orchestrator = is_orch  # R1: восстановить денормализованное поле
        session.needs_switch = bool(db_row.get("needs_switch") or 0)
        raw_hist = db_row.get("session_id_history") or "[]"
        try:
            session.session_id_history = json.loads(raw_hist) if isinstance(raw_hist, str) else raw_hist
        except (json.JSONDecodeError, TypeError):
            session.session_id_history = []
        pct = db_row.get("context_pct", 0) or 0
        tokens = db_row.get("context_tokens", 0) or 0
        if pct or tokens:
            max_t = get_model_spec(model).context_length
            session._last_context = {"percentage": pct, "total_tokens": tokens, "max_tokens": max_t}
        if relay_runtime_changed and recovery_handoff is not None:
            # Do not rewrite the source of an unfinished durable handoff. Recovery
            # must resolve the old route before a flag transition can retire it.
            session.backend_type = db_row.get("backend_type") or "hub"
        elif relay_runtime_changed and session.session_id:
            session.runtime_handoff = await session._build_runtime_handoff()
            session.session_id_history.append({
                "session_id": session.session_id,
                "runtime": db_row.get("backend_type") or "hub",
                "model": model,
                "switched_at": datetime.now(timezone.utc).isoformat(),
                "handoff_mode": "relay_runtime_switch",
            })
            session.session_id_history = session.session_id_history[-10:]
            session.session_id = ""
            session.history_import_source = None
            session._last_cost = 0.0
            from app.session_state import empty_context
            session._last_context = empty_context()
            session.last_summary = ""
        session._current_prompt = current_prompt
        session._template_hash = db_row.get("template_hash") or prompt_template_hash(role)
        if not session.is_root_orchestrator:
            session.on_idle = self._make_idle_callback(db_row["scope"])
            session.on_turn_blocked = self._make_quota_blocked_callback(db_row["scope"])
        confirmed_attempt = get_confirmed_runtime_handoff_attempt(
            session.id, session.session_id,
        )
        if confirmed_attempt is not None:
            locator = str(confirmed_attempt.get("cleanup_locator") or "")
            if (
                session._handoff_cleanup_locator_is_owned(locator)
                and Path(locator).is_dir()
                and confirmed_attempt.get("target_runtime") == session.backend_type
                and confirmed_attempt.get("target_model") == session.model
            ):
                session._handoff_config_dir = locator
            else:
                session._handoff_recovery_required = True
                update_runtime_handoff_status(
                    str(confirmed_attempt["handoff_id"]),
                    "recovery_required",
                    failure_code="handoff_confirmed_target_store_missing",
                )
        if recovery_handoff is not None and relay_runtime_changed:
            session._handoff_recovery_required = True
            update_runtime_handoff_status(
                str(recovery_handoff["handoff_id"]), "recovery_required",
                failure_code="relay_runtime_changed_during_handoff",
            )
        elif recovery_handoff is not None:
            await session.recover_runtime_handoff(
                recovery_handoff,
                list_runtime_handoff_attempts(recovery_handoff["handoff_id"]),
            )
        await session.start()
        return session

    def _find_orchestrator_name(self, scope: str) -> str | None:
        names = [s.name for s in self.sessions.values()
                 if s.is_root_orchestrator and s.scope == scope]
        if len(names) > 1:
            raise ValueError("multiple orchestrators in this project; specify the worker's parent")
        return names[0] if names else None

    def _context_warning(self, worker_name: str) -> str:
        session = next((s for s in self.sessions.values() if s.name == worker_name), None)
        if not session:
            return ""
        pct = session._last_context.get("percentage", 0)
        if pct >= 90:
            return f"\n⚠️ CONTEXT CRITICAL: {pct}% — do NOT send more tasks to this worker"
        return ""

    def _make_idle_callback(self, scope: str):
        async def _on_worker_idle(
                worker_name: str,
                worker_scope: str,
                last_texts: list[str],
                stop_reason: str = "",
                turn_ok: bool = True):
            """Record the unreported end of a turn durably, then try to deliver it now.

            Delivery retries and restart recovery belong to `turn_signals`; nothing here
            may drop the fact on a failed send.
            """
            from app import turn_signals

            worker_scope = (worker_scope or scope).rstrip("/")
            worker_session = next((s for s in self.sessions.values()
                                   if s.name == worker_name and s.scope == worker_scope), None)
            worker_id = worker_session.id if worker_session else ""
            if not worker_id:
                row = get_session_by_name(worker_name, worker_scope)
                worker_id = row["id"] if row else ""
            if not worker_id:
                return
            signal_id = turn_signals.record(
                key=turn_signals.make_key(worker_session, worker_name),
                worker_session_id=worker_id, worker_name=worker_name,
                scope=worker_scope, turn_ok=turn_ok,
                stop_reason=stop_reason,
                summary="\n".join(last_texts[-3:]) if last_texts else "(no output)",
            )
            if signal_id is None:
                return
            logger.info(f"Auto-report: {worker_name} recorded as turn signal {signal_id}")
            await turn_signals.deliver_due(self, [signal_id])
        return _on_worker_idle

    def _make_quota_blocked_callback(self, scope: str):
        async def _on_turn_blocked(worker, error, retained_count: int) -> None:
            message = (
                f"[from:{worker.name}] New worker turn blocked by the quota line; "
                f"{retained_count} queued message(s) retained. {error} "
                "Hub workers must use hubsol; if Sol is unavailable, report the blocker or wait. "
                "Stop and model change remain available."
            )
            parent = None
            if worker.parent_id:
                parent = self.sessions.get(worker.parent_id)
            if parent is None and worker.parent_name:
                parent = self.get_by_name(worker.parent_name, worker.scope)
            if parent is not None and parent.is_orchestrator:
                try:
                    provenance = MessageProvenance(
                        origin="agent", senders=(worker.name,),
                        subtype="quota_blocked",
                    )
                    await self.send(
                        parent.id, message, provenance=provenance,
                    )
                    return
                except Exception as delivery_error:
                    reason = f"{error}; parent delivery failed: {err_text(delivery_error)}"
            else:
                reason = f"{error}; exact parent orchestrator is unavailable"

            from app.notify import report_undelivered

            await report_undelivered(
                self,
                scope=worker.scope or scope,
                worker=worker.name,
                what=f"quota-block notice ({retained_count} queued message(s))",
                reason=reason,
                dedupe_key=f"quota:{worker.id}:{error.decision.provider}",
            )

        return _on_turn_blocked

    # ── Listings ──

    # Поля, которые НЕ едут в списке сессий. Список опрашивается раз в 3 секунды, и его вес —
    # это не скорость, а ВЕРОЯТНОСТЬ ДОСТАВКИ: у юзера между нами и его машиной прозрачный
    # посредник, на котором ответы до ~15 КБ доходят 10 из 10, а крупные — 17 из 33 (#65,
    # замер perf). `system_prompt` — 86.4% веса ответа по проводу (46.9 КБ из 54.3),
    # `last_summary` — ещё 5.9%. Ни одно из двух в списке не читается:
    # промпт берётся отдельным роутом `GET /api/sessions/{name}/prompt` по кнопке 📜,
    # а `last_summary` нужен только серверу (`runtime_handoff`).
    # Понадобилось поле в списке — добавляй осознанно и перемеряй вес: tests/test_manager.py::TestListSessions
    # держит потолок.
    _LIST_OMIT = ("system_prompt", "prompt_overlay", "last_summary", *_SPAWN_COLUMNS)

    def list_sessions(self, scope: str | None = None) -> list[dict]:
        from app.db import get_last_turn_map
        from app.message_deliveries import targets_with_uncertain_delivery
        from app.report_holds import status_map
        result = []
        seen = set()
        for s in tuple(self.sessions.values()):
            if scope is None or s.scope == scope:
                result.append(s.to_dict())
                seen.add(s.id)
        for row in get_all_sessions(scope):
            if row["id"] not in seen:
                if runtime_for_record(row) == "codex" and row.get("session_id"):
                    from app.backend_codex import codex_writer_conflict

                    error = codex_writer_conflict(row["id"], row["session_id"], model=row.get("model", ""))
                    if error is not None:
                        row.update(status="broken", runtime_connection="writer_conflict",
                                   runtime_error=error.envelope())
                result.append(row)
        # Cache-timer metadata is runtime-derived; Codex exposes only an approximate window.
        listed_ids = [row["id"] for row in result]
        turn_map = get_last_turn_map(listed_ids)
        scoped_ids = listed_ids if scope is not None else None
        uncertain_targets = targets_with_uncertain_delivery(scoped_ids)
        report_holds = status_map(scoped_ids)
        from app.codex_speed import codex_speed_view

        for r in result:
            r.update(codex_speed_view(runtime_for_record(r), r["model"], r.get("codex_speed", "standard")))
            r.setdefault("runtime_connection", "not_loaded")
            if r["id"] in uncertain_targets:
                r["delivery_uncertain"] = True
            if r["id"] in report_holds:
                r["report_quota_hold"] = report_holds[r["id"]]
            r["last_turn_ts"] = turn_map.get(r["id"])
            r.update(cache_policy_for_runtime(runtime_for_record(r)))
            lifecycle = self.lifecycle_quarantine(r)
            if lifecycle:
                r["status"] = "quarantined"
                r["lifecycle_status"] = lifecycle
            for omit in self._LIST_OMIT:
                r.pop(omit, None)
        return result

    def get_session_id(self, name: str, scope: str) -> str | None:
        for s in tuple(self.sessions.values()):
            if s.name == name and s.scope == scope:
                return s.id
        db_row = get_session_by_name(name, scope)
        return db_row["id"] if db_row else None

    def _pick_color(self, scope: str | None = None) -> str:
        # Check both in-memory sessions AND DB to avoid duplicates on concurrent spawn / resume.
        colors = self._live_worker_colors(scope)
        used = set(colors)
        for color in COLOR_PALETTE:
            if color not in used:
                return color
        from collections import Counter
        counts = Counter(colors)
        return min(COLOR_PALETTE, key=lambda color: (counts[color], COLOR_PALETTE.index(color)))

    def _live_worker_colors(self, scope: str | None = None) -> list[str]:
        """Return one color per live worker, optionally limited to one project."""
        rows_by_id = {
            row["id"]: row
            for row in get_all_sessions()
            if row.get("status") != "archived"
            and not bool(row.get("is_orchestrator"))
            and (scope is None or row.get("scope") == scope)
        }
        for session in self.sessions.values():
            if session.is_orchestrator or (scope is not None and session.scope != scope):
                continue
            rows_by_id.setdefault(session.id, {"color": session.color})
        return [row["color"] for row in rows_by_id.values() if row.get("color")]

    def reconcile_live_colors(self) -> None:
        """Reassign live worker colors evenly within each project and persist them."""
        from collections import Counter, defaultdict
        from app.db import _conn

        rows_by_id = {
            row["id"]: row
            for row in get_all_sessions()
            if row.get("status") != "archived"
            and not bool(row.get("is_orchestrator"))
        }
        for session in self.sessions.values():
            if session.is_orchestrator:
                continue
            rows_by_id.setdefault(session.id, {
                "id": session.id,
                "scope": session.scope,
                "created_at": session.created_at.isoformat(),
                "color": session.color,
            })

        by_scope = defaultdict(list)
        for row in rows_by_id.values():
            by_scope[row.get("scope") or ""].append(row)
        assignments = {}
        for scope_rows in by_scope.values():
            counts = Counter()
            for row in sorted(scope_rows, key=lambda item: (
                item.get("created_at") or "", item["id"],
            )):
                color = min(
                    COLOR_PALETTE,
                    key=lambda candidate: (counts[candidate], COLOR_PALETTE.index(candidate)),
                )
                assignments[row["id"]] = color
                counts[color] += 1

        with _conn() as connection:
            if assignments:
                connection.executemany(
                    "UPDATE sessions SET color=? WHERE id=? AND status != 'archived' "
                    "AND is_orchestrator=0",
                    [(color, session_id) for session_id, color in assignments.items()],
                )
            connection.execute(
                "UPDATE sessions SET color='' WHERE status != 'archived' "
                "AND is_orchestrator=1",
            )
        for session in self.sessions.values():
            if session.is_orchestrator:
                session.color = ""
                if session.db_row is not None:
                    session.db_row["color"] = ""
                continue
            color = assignments.get(session.id)
            if color is None:
                continue
            session.color = color
            if session.db_row is not None:
                session.db_row["color"] = color

    def stats(self, scope: str | None = None) -> dict:
        return get_stats(scope)

    # ── Startup / Shutdown ──


    REATTACH_PER_SESSION_TIMEOUT_S = 3.0
    REATTACH_TOTAL_BUDGET_S = 15.0

    async def _reattach_active_attachments(
        self,
        active_attachments: dict[str, dict],
        *,
        per_session_timeout_s: float | None = None,
        total_budget_s: float | None = None,
    ) -> dict[str, dict]:
        """Bounded reattach-first pass for active runtime attachments before delivery drains."""
        if not active_attachments:
            return {}
        per_session = max(
            0.05,
            float(
                self.REATTACH_PER_SESSION_TIMEOUT_S
                if per_session_timeout_s is None
                else per_session_timeout_s
            ),
        )
        total_budget = max(
            per_session,
            float(
                self.REATTACH_TOTAL_BUDGET_S
                if total_budget_s is None
                else total_budget_s
            ),
        )
        outcomes: dict[str, dict] = {}
        tasks: dict[str, asyncio.Task] = {}

        async def _probe_one(sid: str, session: AgentSession, attachment: dict) -> tuple[str, dict]:
            try:
                async with self.get_session_lock(sid):
                    self._check_restart_target(session)
                    res = await asyncio.wait_for(
                        session.reattach_turn(attachment, probe_timeout_s=per_session),
                        timeout=per_session,
                    )
                return sid, res if isinstance(res, dict) else {"reattached": False, "status": "failed"}
            except TimeoutError:
                logger.warning("Reattach timed out after %.2fs for %s", per_session, session.name)
                return sid, {"reattached": False, "status": "timeout", "session_id": sid}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Reattach failed for %s: %s", session.name, exc)
                return sid, {"reattached": False, "status": "error", "error": str(exc), "session_id": sid}

        for sid, attachment in active_attachments.items():
            session = self.sessions.get(sid)
            if session is None or not callable(getattr(session, "reattach_turn", None)):
                continue
            tasks[sid] = asyncio.create_task(_probe_one(sid, session, attachment))

        if not tasks:
            return outcomes

        done, pending = await asyncio.wait(tasks.values(), timeout=total_budget)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for sid, task in tasks.items():
            if task in done and not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    outcomes[sid] = {"reattached": False, "status": "error", "error": str(exc), "session_id": sid}
                else:
                    _, result = task.result()
                    outcomes[sid] = result
            else:
                outcomes[sid] = {"reattached": False, "status": "timeout", "session_id": sid}
        return outcomes

    async def auto_resume_all(self) -> None:
        self.reconcile_live_colors()
        from app.db import (
            _conn,
            acknowledge_restart_cut_turns,
            clear_restart_orchestra_wake,
            get_restart_orchestra_wake,
            runtime_attachment_list_active,
        )

        wake_payload = get_restart_orchestra_wake()
        wake_session_id = (
            str(wake_payload.get("session_id") or "")
            if isinstance(wake_payload, dict) else ""
        )
        wake_id = (
            str(wake_payload.get("wake_id") or "")
            if isinstance(wake_payload, dict) else ""
        )
        try:
            active_attachments = {
                row["session_id"]: row for row in runtime_attachment_list_active()
            }
        except Exception as exc:
            logger.warning("Failed to list active runtime attachments: %s", exc)
            active_attachments = {}

        with _conn() as c:
            # Retire legacy inbox rows even when the target is excluded from resume.
            c.execute("""UPDATE restart_inbox SET failed_at=?
                         WHERE delivered_at IS NULL AND failed_at IS NULL
                           AND session_id IN (SELECT id FROM sessions WHERE status='archived')""",
                      (time.time(),))
            # 'interrupted' — graceful shutdown успел пометить оборванный ход;
            # 'running' — не успел (SIGKILL/OOM). Оба означают одно: ход прерван
            # рестартом. Читать только 'running' значило будить лишь тех, кого
            # застал аварийный путь (#160).
            # Capture before resetting statuses, in the same transaction. Loading
            # and the staggered wake-up both await; another crash there must not
            # turn a cut turn into a permanently idle session (V-1057).
            c.execute(
                "INSERT OR IGNORE INTO restart_cut_turns(session_id) "
                "SELECT id FROM sessions WHERE status IN ('running', 'interrupted')"
            )
            # Archived/terminal agents and agents now waiting on their own bg job
            # must not be revived by an obligation from an earlier startup.
            c.execute(
                "DELETE FROM restart_cut_turns WHERE session_id IN "
                "(SELECT id FROM sessions WHERE status NOT IN ('running', 'interrupted', 'idle'))"
            )
            was_running_rows = [dict(r) for r in c.execute(
                "SELECT * FROM sessions WHERE id IN "
                "(SELECT session_id FROM restart_cut_turns)"
            ).fetchall()]
            was_running = {r["id"] for r in was_running_rows}
            was_waiting = {r["id"] for r in c.execute(
                "SELECT id FROM sessions WHERE status = 'waiting'"
            ).fetchall()}
            # Background restore runs after the idle reset below. Retain the
            # original wait set so a missed terminal wake remains visible.
            self._waiting_before_restart = was_waiting
            # A turn cut before the runtime reported its native id (first turn, V-919) has no
            # session_id, yet it is exactly the agent that must continue. Sessions with an
            # active runtime attachment must also load so reattach runs before delivery drains.
            attachment_clause = ""
            attachment_params: tuple[str, ...] = ()
            if active_attachments:
                placeholders = ",".join("?" for _ in active_attachments)
                attachment_clause = f" OR (id IN ({placeholders}) AND status != 'archived')"
                attachment_params = tuple(active_attachments.keys())
            if wake_session_id:
                resumable = [dict(r) for r in c.execute(
                    "SELECT * FROM sessions WHERE ((session_id IS NOT NULL OR effort='persistent') "
                    "AND status IN ('running', 'interrupted', 'idle', 'waiting')) "
                    "OR id IN (SELECT session_id FROM restart_cut_turns) "
                    f"OR (id = ? AND status != 'archived'){attachment_clause}",
                    (wake_session_id, *attachment_params),
                ).fetchall()]
            else:
                resumable = [dict(r) for r in c.execute(
                    "SELECT * FROM sessions WHERE ((session_id IS NOT NULL OR effort='persistent') "
                    "AND status IN ('running', 'interrupted', 'idle', 'waiting')) "
                    f"OR id IN (SELECT session_id FROM restart_cut_turns){attachment_clause}",
                    attachment_params,
                ).fetchall()]
            c.execute("UPDATE sessions SET status='idle' "
                      "WHERE status IN ('running', 'interrupted', 'waiting')")

        # R1: load orchestrators first — workers need their parent_name resolved,
        # and the orchestrator's on_idle callback registered before workers resume
        orchs = [r for r in resumable if bool(r.get("is_orchestrator")) or is_orchestrator_role(r.get("role", "worker"))]
        workers = [r for r in resumable if not (bool(r.get("is_orchestrator")) or is_orchestrator_role(r.get("role", "worker")))]
        pending_handoffs = {
            row["session_id"]: row for row in list_latest_runtime_handoffs()
        }

        not_continued = []
        unavailable = set()
        wake_handled = False
        loaded_rows: list[tuple[dict, AgentSession]] = []
        for kind, rows in (("orchestrator", orchs), ("worker", workers)):
            for row in rows:
                if row["id"] in self.sessions:
                    if row["id"] == wake_session_id:
                        wake_handled = True
                    continue
                try:
                    async with self.get_session_lock(row["id"]):
                        if row["id"] in self.sessions:
                            continue
                        current = get_session(row["id"])
                        require_target(current)
                        session = await self._load_from_db(
                            current, recovery_handoff=pending_handoffs.get(row["id"]),
                        )
                        self.sessions[session.id] = session
                    logger.info("Resumed %s: %s", kind, row["name"])
                    loaded_rows.append((row, session))
                except Exception as e:
                    if isinstance(e, TargetUnavailable):
                        from app.message_deliveries import fail_pending_target

                        with _conn() as c:
                            fail_pending_target(c, row["id"], str(e))
                        unavailable.add(row["id"])
                        active_attachments.pop(row["id"], None)
                    logger.error("Failed to resume %s %s: %s", kind, row["name"], e)
                    if row["id"] == wake_session_id and wake_id:
                        clear_restart_orchestra_wake(expected_wake_id=wake_id)
                        wake_handled = True
                    if row["id"] in was_running:
                        not_continued.append(row)

        # Bounded reattach-first pass BEFORE message_deliveries / restart_inbox drains:
        # sessions that reattach transition to RUNNING immediately so queued steers land
        # on the live turn rather than starting duplicate turns.
        reattach_outcomes = await self._reattach_active_attachments(active_attachments)
        self._last_reattach_outcomes = reattach_outcomes
        reattached_ids = {
            sid for sid, res in reattach_outcomes.items() if res.get("reattached")
        }
        unknown_submission_ids = {
            sid for sid, res in reattach_outcomes.items()
            if res.get("block_restart_notice")
            or res.get("status") == "unknown_submission"
            or res.get("code") == "UNKNOWN_SUBMISSION"
        }
        if reattached_ids or unknown_submission_ids:
            acknowledge_restart_cut_turns(sorted(reattached_ids | unknown_submission_ids))

        # V-1160: a death before the cut turn's recovery intent left its steers SUBMITTED.
        # Skip sessions that silently reattached to their still-live turn.
        from app.message_deliveries import requeue_cut_turn_steers
        for row in was_running_rows:
            if row["id"] in reattached_ids or row["id"] in unavailable:
                continue
            try:
                await asyncio.to_thread(requeue_cut_turn_steers, row["id"])
            except Exception as error:
                logger.error("cut-turn steer recovery failed for %s: %s", row["name"], error)

        remaining_cut_rows = [
            row for row in was_running_rows
            if row["id"] not in reattached_ids and row["id"] not in unknown_submission_ids
        ]
        agy_restart_slot = 0
        for row, session in loaded_rows:
            sid = row["id"]
            # The runner must be adopted before interrupting an overdue turn.
            if getattr(session, "effort", None) == "persistent":
                if not session.persistent_time_left():
                    await self._watch_persistent_deadline(session)
                    acknowledge_restart_cut_turns([sid])
                    continue
                self._arm_persistent_deadline(session)
            if sid == wake_session_id and wake_payload:
                wake_handled = True
                was_cut = (
                    sid in was_running
                    and sid not in reattached_ids
                    and sid not in unknown_submission_ids
                )
                if was_cut:
                    session._restart_cut_pending = True
                wake_args = (session, row, wake_payload)
                wake_kwargs = {
                    "was_cut": was_cut,
                    "cut_rows": remaining_cut_rows,
                }
                if self._defer_restart_wake:
                    self._deferred_restart_wakes.append((wake_args, wake_kwargs))
                else:
                    self._spawn_restart_wake(*wake_args, **wake_kwargs)
            elif sid in reattached_ids:
                continue
            elif sid in unknown_submission_ids:
                continue
            elif sid in was_waiting:
                from app.bg_jobs import bg_manager
                if bg_manager and bg_manager.has_active_jobs(sid):
                    session.status = AgentStatus.WAITING
                    session._persist()
            elif sid in was_running:
                session._restart_cut_pending = True
                stagger_s: float | None = None
                if (
                    getattr(session, "backend_type", "") == "antigravity"
                    or str(getattr(session, "model", "") or "").startswith(("antigravity/", "hub-gemini-"))
                ):
                    stagger_s = AUTO_RESUME_AGY_STAGGER_S * (agy_restart_slot + 1)
                    agy_restart_slot += 1
                spawn_supervised(
                    self._inject_restart_notice(session, row, stagger_s=stagger_s),
                    f"уведомление о рестарте для {session.name}",
                )

        if wake_session_id and wake_id and not wake_handled:
            clear_restart_orchestra_wake(expected_wake_id=wake_id)
        # V-680 told the parent about every restart-cut turn, which read as a failure and
        # made orchestrators intervene while the worker was already continuing (V-919).
        # The continued turn reports its own end; only a turn that cannot continue is
        # signalled here.
        if self._signal_restart_cut_turns(not_continued) and not_continued:
            acknowledge_restart_cut_turns([row["id"] for row in not_continued])

    @staticmethod
    def _signal_restart_cut_turns(rows: list[dict]) -> bool:
        if not rows:
            return True
        from app import turn_signals
        try:
            turn_signals.record_interrupted_by_restart(rows)
            return True
        except Exception as error:
            logger.error("turn signals for restart-interrupted turns failed: %s: %s",
                         type(error).__name__, error)
            return False

    def _check_restart_target(self, session) -> None:
        from app.db import _conn
        from app.message_deliveries import fail_pending_target

        try:
            require_target(get_session(session.id))
            if self.sessions.get(session.id) is not session:
                raise TargetUnavailable("session_removed")
            require_target(session)
        except TargetUnavailable as error:
            with _conn() as connection:
                fail_pending_target(connection, session.id, str(error))
            raise

    async def _inject_restart_orchestra_wake(
        self,
        session: AgentSession,
        row: dict,
        wake_payload: dict,
        *,
        was_cut: bool,
        cut_rows: list[dict],
    ) -> None:
        from app.db import acknowledge_restart_cut_turns, clear_restart_orchestra_wake

        wake_id = str(wake_payload.get("wake_id") or "")
        await asyncio.sleep(2.0)
        if getattr(session, "_manually_interrupted", False) is True:
            if wake_id:
                clear_restart_orchestra_wake(expected_wake_id=wake_id)
            if was_cut:
                acknowledge_restart_cut_turns([session.id])
                session._restart_cut_pending = False
            return
        try:
            self._check_restart_target(session)
            merged_cuts = list(dict.fromkeys([
                *(str(name) for name in (wake_payload.get("cut_names") or []) if name),
                *(str(r.get("name")) for r in cut_rows if r.get("name")),
            ]))
            cut_text = ", ".join(merged_cuts) if merged_cuts else "none"
            reason = str(wake_payload.get("reason") or "").strip() or "(none)"
            message = (
                f"[platform] Orchestra restart completed. "
                f"MainPID={os.getpid()}; cut_names=[{cut_text}]; reason={reason}."
            )
            if was_cut:
                message += " " + restart_notice_text(row)
            provenance = MessageProvenance(
                origin="platform",
                senders=("Orchestra",),
                subtype="restart_wake",
                ref=wake_id,
            )
            await self.send(session.id, message, provenance=provenance)
            await session._drain_persist()
            still_queued = any(
                item == provenance
                for item in (getattr(session, "_pending_acp_provenance", None) or ())
            )
            if not still_queued:
                if wake_id:
                    clear_restart_orchestra_wake(expected_wake_id=wake_id)
                if was_cut:
                    acknowledge_restart_cut_turns([session.id])
                    session._restart_cut_pending = False
            logger.info("Restart wake injected: %s (MainPID=%d)", session.name, os.getpid())
        except Exception as e:
            logger.warning("Failed to inject restart wake to %s: %s", session.name, e)
            if wake_id:
                clear_restart_orchestra_wake(expected_wake_id=wake_id)
            if was_cut and self._signal_restart_cut_turns([row]):
                acknowledge_restart_cut_turns([session.id])
                session._restart_cut_pending = False

    async def _inject_restart_notice(
        self,
        session: AgentSession,
        row: dict,
        *,
        stagger_s: float | None = None,
    ) -> None:
        from app.db import acknowledge_restart_cut_turns
        import random
        # Deterministic stagger for Antigravity cold starts avoids simultaneous
        # `agy` spawn/setup stampedes (60s ACP setup timeout); non-Antigravity
        # runtimes keep the existing random spread over 3..15s.
        if stagger_s is not None:
            await asyncio.sleep(max(0.0, float(stagger_s)))
        else:
            await asyncio.sleep(3 + random.uniform(0, 12))
        if getattr(session, "_manually_interrupted", False) is True:
            acknowledge_restart_cut_turns([session.id])
            session._restart_cut_pending = False
            return
        try:
            self._check_restart_target(session)
            provenance = MessageProvenance(
                origin="system", senders=("system",), subtype="restart",
            )
            await self.send(
                session.id, restart_notice_text(row), provenance=provenance,
            )
            # The new running/finished state must reach disk before dropping the
            # recovery obligation. Cancellation keeps it pending for next startup.
            await session._drain_persist()
            still_queued = any(
                item == provenance
                for item in (getattr(session, "_pending_acp_provenance", None) or ())
            )
            if not still_queued:
                acknowledge_restart_cut_turns([session.id])
                session._restart_cut_pending = False
            logger.info(f"Restart notice injected: {session.name}")
        except Exception as e:
            logger.warning(f"Failed to inject restart notice to {session.name}: {e}")
            if self._signal_restart_cut_turns([row]):
                acknowledge_restart_cut_turns([session.id])
                session._restart_cut_pending = False

    async def _periodic_worktree_cleanup(self) -> None:
        WT_CLEANUP_INTERVAL = 24 * 3600
        try:
            from app.workspace import cleanup_stale_worktrees
            removed = await asyncio.to_thread(cleanup_stale_worktrees)
            if removed:
                logger.info(f"Startup worktree cleanup: removed {len(removed)} stale worktree(s)")
        except Exception as e:
            logger.warning(f"Startup worktree cleanup failed: {e}")
        while True:
            try:
                await asyncio.sleep(WT_CLEANUP_INTERVAL)
                from app.workspace import cleanup_stale_worktrees
                removed = await asyncio.to_thread(cleanup_stale_worktrees)
                if removed:
                    logger.info(f"Periodic worktree cleanup: removed {len(removed)} stale worktree(s)")
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"Periodic worktree cleanup failed: {e}")


    async def _periodic_hub_sweep(self) -> None:
        """Observe retained Hub records; absence/age never authorizes purge."""
        await asyncio.sleep(120)
        from app.backend_hub import sweep_orphans
        while True:
            try:
                rows = await asyncio.to_thread(get_all_sessions)   # archived rows are excluded
                live = {os.path.realpath(r["worktree_path"]): r.get("session_id") or ""
                        for r in rows if r.get("worktree_path")}
                # A first hub turn owns its workspace before its turn_end persists the id.
                # Read loaded sessions after the DB snapshot, without yielding before the sweep.
                for session in self.sessions.values():
                    worktree = os.path.realpath(session.worktree_path) if session.worktree_path else ""
                    if worktree in live:
                        live[worktree] = (
                            getattr(session._backend, "session_id", None) or session.session_id or "")
                report = await sweep_orphans(live)
                if report["released"] or report["remote_dirs"] or report["projects"] or report["errors"]:
                    logger.info("hub sweep: %s", report)
                from app.backend_hub import cleanup_orphaned_hub_artifacts
                janitor_report = await cleanup_orphaned_hub_artifacts(
                    live_worktrees=set(live.keys()),
                    live_ws_ids={ws for ws in live.values() if ws},
                )
                if (janitor_report["projects_deleted"] or janitor_report["threads_archived"]
                        or janitor_report["dirs_removed"] or janitor_report["traces_scrubbed"]
                        or janitor_report["errors"]):
                    logger.info("hub orphan janitor: %s", janitor_report)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"hub sweep failed: {e}")
            await asyncio.sleep(6 * 3600)

    async def _periodic_rules_link(self) -> None:
        from app import rules_link
        while True:
            try:
                await rules_link.sweep(self)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"rules_link sweep failed: {e}")
            await asyncio.sleep(rules_link.SWEEP_SECONDS)

    async def _periodic_temp_rules(self) -> None:
        next_gc = 0.0
        while True:
            try:
                if time.monotonic() >= next_gc:
                    next_gc = time.monotonic() + temp_rules.GC_INTERVAL_SECONDS
                    collected = await asyncio.to_thread(temp_rules.gc_expired)
                    if collected:
                        logger.info("temp rules: collected %s expired rules", collected)
                await temp_rules.notify_due(self)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"temp rules sweep failed: {e}")
            await asyncio.sleep(60)

    async def _periodic_claude_history_usage(self) -> None:
        interval = 6 * 60 * 60
        while True:
            try:
                from app.claude_history_usage import collect_history_usage
                result = await asyncio.to_thread(collect_history_usage)
                logger.info(
                    "Claude history usage collected: %d file(s), %d message(s), %d malformed line(s)",
                    result["files"], result["messages"], result["malformed_lines"],
                )
            except asyncio.CancelledError:
                return
            except Exception as error:
                logger.warning("Claude history usage collection failed: %s", error)
            await asyncio.sleep(interval)

    async def drain_restart_persistence(self) -> dict:
        """Flush every current session's queued persistence before restart signalling."""
        sessions = list(self.sessions.values())
        results = await asyncio.gather(
            *(session._drain_handoff_log_writes() for session in sessions),
            return_exceptions=True,
        )
        losses = []
        retried_log_writes = 0
        for session, result in zip(sessions, results):
            if isinstance(result, BaseException):
                losses.append({
                    "session_id": session.id,
                    "session_name": session.name,
                    "reason": f"{type(result).__name__}: {result}",
                })
            elif isinstance(result, dict):
                retried_log_writes += int(result.get("retried_log_writes", 0) or 0)
        outcome = {"ok": not losses, "drained": len(sessions)}
        if retried_log_writes:
            outcome["retried_log_writes"] = retried_log_writes
        if losses:
            outcome["losses"] = losses
        return outcome


    async def shutdown_all(self) -> None:
        background_tasks = [
            task for task in (
                getattr(self, '_cleanup_task', None),
                getattr(self, '_wt_cleanup_task', None),
            )
            if task is not None
        ]
        for task in background_tasks:
            if not task.done():
                task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        self._cleanup_task = None
        self._wt_cleanup_task = None
        sessions = list(self.sessions.values())
        results = await asyncio.gather(
            *(session.stop() for session in sessions),
            return_exceptions=True,
        )
        for session, result in zip(sessions, results):
            if isinstance(result, BaseException):
                logger.warning(
                    "session '%s' stop failed on shutdown: %s",
                    session.name,
                    result,
                )
        self.sessions.clear()
        self._session_locks.clear()
