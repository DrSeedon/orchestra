"""Временные правила агентам: файл в git проекта, блок в системном промпте, пока действуют.

Правило — это решение, которое должно гулять по git вместе с проектом (решение владельца
2026-10-17: «Всё в гите»), поэтому текст и метаданные лежат в `.orchestra/temp-rules.yaml`
основного checkout проекта; правила на все проекты — в таком же файле репозитория Orchestra.
Инструменты `temp_rule_*` меняют файл и коммитят ровно его. Промпт собирается из файла при
каждом вызове: ручная правка или `git pull` вступают в силу со следующего хода, истёкшее
правило пропадает само. В БД остаётся только изменяемое состояние напоминаний.

Все новые правила имеют TTL. Старые `permanent` продолжают действовать до явного
решения оркестратора и помечаются как просроченный долг, а не получают выдуманную дату.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4

import yaml

from app import db
from app.prompting import is_orchestrator_role

logger = logging.getLogger(__name__)

# Project that may set rules for every project at once.
ORCHESTRA_SCOPE = str(db._REPO_ROOT)
ORCHESTRA_ORCHESTRATOR = "Orchestra-orchestrator"
GLOBAL = "*"
THIS = "this"  # stored in the file instead of a machine-specific path
STORED_MODES = ("expires", "review", "permanent")
DEFAULT_TTL = timedelta(hours=72)
MAX_TTL = timedelta(days=14)
GC_GRACE = timedelta(days=7)
GC_INTERVAL_SECONDS = 3600
MAX_TEXT = 350
MAX_REASON = 400
MAX_PROJECT_RULES = 5
MAX_GLOBAL_RULES = 3
MAX_BLOCK = 1500
FAILURE_BUCKETS = frozenset({"model", "skill_or_rules", "tool_or_harness", "test_or_fixture", "infra"})
NON_PROMPT_FAILURE_BUCKETS = frozenset({"tool_or_harness", "test_or_fixture", "infra"})


def check_failure_bucket(bucket: str) -> str:
    if not isinstance(bucket, str) or bucket not in FAILURE_BUCKETS:
        raise RuleError(422, "failure_bucket must be model|skill_or_rules|tool_or_harness|test_or_fixture|infra")
    if bucket in NON_PROMPT_FAILURE_BUCKETS:
        raise RuleError(422, "Do not create prompt rules for this failure_bucket; fix code/fixture or file report_bug")
    return bucket

RULES_FILE = Path(".orchestra") / "temp-rules.yaml"
_BLOCK = re.compile(r"\n*(<temporary-rules>.*?</temporary-rules>)", re.DOTALL)
_OPEN = "<temporary-rules>\n"
_CLOSE = "\n</temporary-rules>"
_RULE_TAGS = ("<temporary-rules>", "</temporary-rules>")
_FILE_HEADER = (
    "# Temporary agent rules, managed by the temp_rule_* tools; hand edits and git pulls are honoured.\n"
    "# New rules expire; undated legacy permanent entries require explicit review.\n"
)
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
# HTTP mutations execute in worker threads. A global addition and a local addition
# must not both admit themselves against the same combined prompt budget.
_budget_lock = threading.Lock()
_warned: set[tuple[str, str]] = set()


class RuleError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value) -> datetime:
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            raise RuleError(422, "expires_at must be an ISO UTC timestamp, e.g. 2026-10-20T07:00Z")
    if moment.tzinfo is None:
        raise RuleError(422, "expires_at must carry a timezone (use Z for UTC)")
    try:
        return moment.astimezone(timezone.utc)
    except OverflowError as error:
        raise RuleError(422, "expires_at is out of range") from error


def _norm(scope: str) -> str:
    return (scope or "").rstrip("/")


def _warn_once(path: Path, key: str, message: str) -> None:
    if (str(path), key) not in _warned:
        _warned.add((str(path), key))
        logger.warning("temporary rules %s: %s", path, message)


# ── file storage ──

def _path(scope: str) -> Path:
    if _norm(scope) == _norm(ORCHESTRA_SCOPE):
        from app.overlay import overlay_temp_rules_file

        overlay_path = overlay_temp_rules_file()
        if overlay_path is not None:
            return overlay_path
    return Path(scope) / RULES_FILE


def _validate(entry) -> str:
    """'' when the entry is usable, else why it is skipped."""
    if not isinstance(entry, dict):
        return "entry is not a mapping"
    for key in ("id", "text", "reason", "author"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            return f"missing {key}"
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", entry["id"]):
        return "invalid rule id"
    if any(tag in entry["text"] for tag in _RULE_TAGS):
        return "text contains a temporary-rules tag"
    try:
        check_failure_bucket(entry.get("failure_bucket", "skill_or_rules"))
    except RuleError as error:
        return error.detail
    targets = entry.get("targets")
    if not isinstance(targets, list) or not targets or not all(isinstance(t, str) and t.strip() for t in targets):
        return "targets must be a non-empty list"
    if entry.get("mode") not in STORED_MODES:
        return f"mode must be {'|'.join(STORED_MODES)}"
    if entry.get("project", THIS) not in (THIS, GLOBAL):
        return f"project must be {THIS} or {GLOBAL}"
    if entry["mode"] != "permanent":
        try:
            _parse_utc(entry.get("expires_at"))
        except RuleError as error:
            return f"mode {entry['mode']} needs a valid date: {error.detail}"
    return ""


def _read(scope: str, *, strict: bool = False) -> list[dict]:
    """Valid entries of the scope's file; broken ones are skipped with one warning each."""
    path = _path(scope)
    if strict and (path.is_symlink() or path.parent.is_symlink()):
        raise RuleError(409, f"refusing to write a rules file through a symlink: {path}")
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as error:
        if strict:
            raise RuleError(409, f"cannot read {path}: {error}") from error
        _warn_once(path, "unreadable", f"unreadable, ignored: {error}")
        return []
    try:
        data = yaml.safe_load(raw)
        if data is None:
            data = {}
        if not isinstance(data, dict) or (strict and data.keys() - {"rules"}):
            raise ValueError("expected a mapping containing only a rules list")
        entries = data.get("rules", [])
        if not isinstance(entries, list):
            raise ValueError("`rules` must be a list")
    except (yaml.YAMLError, ValueError) as error:
        if strict:
            raise RuleError(409, f"{path} is not valid YAML with a rules list: {error}")
        _warn_once(path, "parse", f"not valid, all its rules ignored: {error}")
        return []
    good = []
    seen = set()
    for entry in entries:
        problem = _validate(entry)
        if not problem and entry["id"] in seen:
            problem = "duplicate id"
        if problem:
            name = entry.get("id", "?") if isinstance(entry, dict) else "?"
            if strict:
                raise RuleError(409, f"{path}: fix invalid entry {name} before editing: {problem}")
            _warn_once(path, f"{name}:{problem}", f"entry {name} skipped: {problem}")
            continue
        seen.add(entry["id"])
        good.append({**entry, "project": entry.get("project", THIS)})
    return good


def _dump(entries: list[dict]) -> str:
    plain = []
    for e in entries:
        item = dict(e)
        if item.get("expires_at") is None:
            item.pop("expires_at", None)
        for key in ("expires_at", "created_at"):
            if isinstance(item.get(key), datetime):
                item[key] = item[key].isoformat()
        plain.append(item)
    return _FILE_HEADER + yaml.safe_dump(
        {"rules": plain}, sort_keys=False, allow_unicode=True, default_flow_style=False, width=100)


def _git(root: str, *args: str):
    from app.rules_link import _git as run

    return run(Path(root), *args)


def _is_repo(root: str) -> bool:
    return _git(root, "rev-parse", "--show-toplevel").returncode == 0


def _git_blocker(root: str) -> str:
    """Why a commit here is unsafe; '' = go ahead. A non-repository is not a blocker (file only)."""
    from app.rules_link import _IN_PROGRESS
    from app.workspace import resolve_base_branch

    if not _is_repo(root):
        return ""
    if _git(root, "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
        return "repository has no commits"
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    if not branch:
        return "HEAD is detached"
    try:
        mainline = resolve_base_branch(root)
    except ValueError as error:
        return f"mainline unknown: {error}"
    if branch != mainline:
        return f"checked-out branch is {branch}, not mainline {mainline}"
    for name in _IN_PROGRESS:
        marker = _git(root, "rev-parse", "--git-path", name).stdout.strip()
        if marker and (Path(root) / marker if not os.path.isabs(marker) else Path(marker)).exists():
            return f"a git operation is in progress ({name})"
    return ""


def _lock_for(scope: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(_norm(scope), threading.Lock())


def _replace_bytes(path: Path, data: bytes) -> None:
    """Keep simultaneous turn assembly from reading a partially written YAML file."""
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            tmp.chmod(mode)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _write_and_commit(scope: str, entries: list[dict], message: str, *, strict: bool = True) -> None:
    """Replace the file and commit exactly it; on failure restore the original bytes.

    `strict=False` (migration only) keeps the written file when git refuses, so a rule that
    is already in force is never dropped just because a commit was impossible.
    """
    path = _path(scope)
    is_overlay_path = path != Path(scope) / RULES_FILE
    if not is_overlay_path:
        from app.orchestra_layout import has_effective_layout

        if not has_effective_layout(Path(scope)):
            # Creating `.orchestra/` in a project without a layout would make its prompt assembly fail.
            raise RuleError(409, f"{scope} has no .orchestra/layout.json; temporary rules need an Orchestra project")
    git_root = str(path.parent) if is_overlay_path else scope
    git_rel = path.name if is_overlay_path else str(RULES_FILE)
    blocker = _git_blocker(git_root)
    if blocker:
        if strict:
            raise RuleError(409, f"cannot record the rule in git: {blocker}")
        logger.warning("temporary rules %s written without a commit: %s", scope, blocker)
    original = path.read_bytes() if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_bytes(path, _dump(entries).encode())
    if blocker or not _is_repo(git_root):
        return

    def rollback() -> None:
        if original is None:
            path.unlink(missing_ok=True)
        else:
            _replace_bytes(path, original)
        _git(git_root, "reset", "-q", "--", git_rel)

    added = _git(git_root, "add", "--", git_rel)
    if added.returncode == 0:
        done = _git(git_root, "commit", "-m", message, "--only", "--", git_rel)
    if added.returncode != 0 or done.returncode != 0:
        detail = (added.stderr if added.returncode else done.stderr or done.stdout).strip()
        if not strict:
            logger.warning("temporary rules %s written without a commit: %s", scope, detail)
            return
        rollback()
        raise RuleError(409, f"git could not commit the rules file: {detail}")


def _mutate(scope: str, change, message_of) -> dict:
    """Read-modify-write-commit under one lock; `change(entries)` returns the touched entry."""
    scope = _norm(scope)
    ensure_migrated()
    with _budget_lock, _lock_for(scope):
        entries = _read(scope, strict=True)
        original = list(entries)
        touched = change(entries)
        if entries != original:
            _write_and_commit(scope, entries, message_of(touched))
    return touched


# ── authorization ──

def _is_orchestra_orchestrator(actor: dict) -> bool:
    return (
        actor.get("name") == ORCHESTRA_ORCHESTRATOR
        and _norm(actor.get("scope")) == _norm(ORCHESTRA_SCOPE)
    )


def _require_orchestrator(actor: dict | None) -> dict:
    if not actor or not (
        actor.get("is_orchestrator") or is_orchestrator_role(actor.get("role") or "")
    ):
        raise RuleError(403, "temporary rules can be managed by orchestrators only")
    return actor


def _authorize(actor: dict, entry_project: str, file_scope: str) -> None:
    """Own project only; every project (`*`) only for the Orchestra project orchestrator."""
    if entry_project == GLOBAL:
        if not _is_orchestra_orchestrator(actor):
            raise RuleError(403, "rules for all projects can be set only by the Orchestra project orchestrator")
    elif _norm(file_scope) != _norm(actor.get("scope")):
        raise RuleError(403, "an orchestrator can manage rules of its own project only")


def _view(row: dict, scope: str, now: datetime) -> dict:
    legacy = row["mode"] == "permanent"
    active = _is_active(row, now)
    return {**{k: row[k] for k in ("id", "mode", "text", "reason", "author", "failure_bucket") if k in row},
            "targets": list(row["targets"]), "expires_at": _iso(row.get("expires_at")),
            "created_at": _iso(row.get("created_at")), "author_name": row["author"],
            "project": GLOBAL if row["project"] == GLOBAL else _norm(scope),
            "active": active, "status": "legacy_permanent" if legacy else "active" if active else "expired",
            "legacy_permanent": legacy, "overdue": legacy}


def _iso(value):
    return value.isoformat() if isinstance(value, date) else value


def _check_targets(targets: list[str]) -> list[str]:
    cleaned = [t.strip() for t in targets if isinstance(t, str) and t.strip()]
    if not cleaned:
        raise RuleError(422, "targets is required: all | orchestrators | workers | <role> | agent:<name>")
    return cleaned


def _check_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise RuleError(422, "rule text is required")
    if any(tag in text for tag in _RULE_TAGS):
        raise RuleError(422, "rule text must not contain the temporary-rules tag")
    if len(text) > MAX_TEXT:
        raise RuleError(422, f"rule text must be at most {MAX_TEXT} characters; put details in project docs")
    return text


def _check_reason(reason: str) -> str:
    reason = (reason or "").strip()
    if not reason:
        raise RuleError(422, "reason is required: why the rule exists and what caused it")
    if len(reason) > MAX_REASON:
        raise RuleError(422, f"reason must be at most {MAX_REASON} characters")
    return reason


def _check_mode(mode: str) -> None:
    if mode != "expires":
        raise RuleError(422, "only mode=expires is supported; put durable rules in project instructions")


def _deadline(now: datetime, ttl: str, expires_at: str) -> str:
    if ttl and expires_at:
        raise RuleError(422, "pass ttl or expires_at, not both")
    if expires_at:
        deadline = _parse_utc(expires_at)
    elif ttl:
        match = re.fullmatch(r"([0-9]{1,3})([hd])", ttl.strip())
        if not match:
            raise RuleError(422, "ttl must be a positive number of hours or days (e.g. 72h or 14d)")
        amount = int(match[1])
        deadline = now + (timedelta(days=amount) if match[2] == "d" else timedelta(hours=amount))
    else:
        deadline = now + DEFAULT_TTL
    if deadline <= now:
        raise RuleError(422, "expires_at is in the past or now (ttl must be positive)")
    if deadline - now > MAX_TTL:
        raise RuleError(422, "temporary rule TTL cannot exceed 14 days")
    return deadline.isoformat()


def add_rule(
    actor: dict | None, text: str, reason: str, targets: list[str], mode: str = "expires",
    expires_at: str = "", *, ttl: str = "", project: str = "", failure_bucket: str = "skill_or_rules",
) -> dict:
    actor = _require_orchestrator(actor)
    failure_bucket = check_failure_bucket(failure_bucket)
    text = _check_text(text)
    reason = _check_reason(reason)
    _check_mode(mode)
    project = (project or actor.get("scope") or "").strip()
    stored_project = GLOBAL if project == GLOBAL else THIS
    if project != GLOBAL and _norm(project) != _norm(actor.get("scope")):
        raise RuleError(403, "an orchestrator can manage rules of its own project only")
    _authorize(actor, stored_project, actor["scope"])
    file_scope = ORCHESTRA_SCOPE if project == GLOBAL else actor["scope"]
    created = _now()
    deadline = _deadline(created, ttl, expires_at)
    entry = {
        "id": f"rule-{uuid4().hex[:12]}",
        "project": stored_project, "mode": mode,
        "expires_at": deadline,
        "targets": _check_targets(targets), "author": actor["name"],
        "created_at": created.isoformat(), "text": text, "reason": reason, "failure_bucket": failure_bucket,
    }
    def change(entries):
        _check_budgets(file_scope, entries, entry, _now())
        entries.append(entry)
        return entry

    _mutate(file_scope, change, lambda e: f"temp-rules: set {e['id']} ({e['mode']})")
    return _view(entry, file_scope, created)


def _is_active(row: dict, now: datetime) -> bool:
    return row["mode"] == "permanent" or _parse_utc(row["expires_at"]) > now


def _file_scopes(scope: str) -> list[str]:
    scopes = [_norm(scope)]
    if _norm(ORCHESTRA_SCOPE) not in scopes:
        scopes.append(_norm(ORCHESTRA_SCOPE))
    return scopes


def _owned(scope: str, entries: list[dict]):
    for row in entries:
        if row["project"] == THIS or scope == _norm(ORCHESTRA_SCOPE):
            yield row
        else:
            _warn_once(_path(scope), f"{row['id']}:foreign-global",
                       f"entry {row['id']} is global but not in the Orchestra repository; ignored")


def _sorted_pairs(pairs):
    return sorted(pairs, key=lambda p: (str(_iso(p[1].get("created_at"))), p[1]["id"], p[0]))


def _visible(scope: str) -> list[tuple[str, dict]]:
    """(file scope, entry) pairs that apply to a project, ordered by creation time then id."""
    return _sorted_pairs(
        (fs, row) for fs in _file_scopes(scope) for row in _owned(fs, _read(fs))
        if row["project"] == GLOBAL or fs == _norm(scope)
    )


def list_rules(
    actor: dict | None, *, include_inactive: bool = False, all_projects: bool = False,
) -> list[dict]:
    actor = _require_orchestrator(actor)
    if all_projects and not _is_orchestra_orchestrator(actor):
        raise RuleError(403, "only the Orchestra project orchestrator may list rules of all projects")
    ensure_migrated()
    now = _now()
    pairs = _sorted_pairs(
        (fs, row) for fs in _project_scopes() for row in _owned(fs, _read(fs))
    ) if all_projects else _visible(actor["scope"])
    return [_view(row, fs, now) for fs, row in pairs if include_inactive or _is_active(row, now)]


def _locate(actor: dict, rule_id: str) -> tuple[str, dict]:
    ensure_migrated()
    for file_scope, entry in _visible(actor["scope"]):
        if entry["id"] == rule_id:
            return file_scope, entry
    raise RuleError(404, f"no such rule: {rule_id}")


def remove_rule(actor: dict | None, rule_id: str) -> dict:
    actor = _require_orchestrator(actor)
    file_scope, found = _locate(actor, rule_id)
    _authorize(actor, found["project"], file_scope)

    def change(entries):
        for i, e in enumerate(entries):
            if e["id"] == rule_id:
                _authorize(actor, e["project"], file_scope)
                return entries.pop(i)
        raise RuleError(404, f"no such rule: {rule_id}")

    _mutate(file_scope, change, lambda e: f"temp-rules: remove {rule_id}")
    return {"ok": True, "id": rule_id}


def update_rule(
    actor: dict | None, rule_id: str, *, ttl: str = "", expires_at: str = "",
    text: str | None = None, reason: str | None = None,
    targets: list[str] | None = None, mode: str | None = None,
) -> dict:
    """Edit supplied fields in place; only an explicit TTL/date changes the deadline."""
    actor = _require_orchestrator(actor)
    if mode is not None:
        _check_mode(mode)
    renew = bool(ttl or expires_at)
    if not (renew or any(v is not None for v in (text, reason, targets))):
        raise RuleError(422, "pass a field to update, ttl, or expires_at")
    file_scope, found = _locate(actor, rule_id)
    _authorize(actor, found["project"], file_scope)

    def change(entries):
        for i, row in enumerate(entries):
            if row["id"] != rule_id:
                continue
            _authorize(actor, row["project"], file_scope)
            now = _now()
            if not renew and (row["mode"] == "permanent" or (mode is not None and row["mode"] != mode)):
                raise RuleError(422, "supply ttl or expires_at to convert a legacy rule")
            updated = {
                **row,
                "text": _check_text(row["text"] if text is None else text),
                "reason": row["reason"] if reason is None else _check_reason(reason),
                "targets": row["targets"] if targets is None else _check_targets(targets),
            }
            if renew:
                updated.update(mode="expires", expires_at=_deadline(now, ttl, expires_at))
            if any(row.get(k) != updated.get(k) for k in ("text", "targets", "expires_at", "mode")):
                _check_budgets(file_scope, entries, updated, now)
            entries[i] = updated
            return updated
        raise RuleError(404, f"no such rule: {rule_id}")

    entry = _mutate(
        file_scope, change,
        lambda e: f"temp-rules: update {rule_id} ({e['mode']})",
    )
    return _view(entry, file_scope, _now())


def _applies(row: dict, *, role: str, is_orch: bool, name: str) -> bool:
    for target in row["targets"]:
        if target == "all":
            return True
        if target == "orchestrators":
            if is_orch:
                return True
        elif target == "workers":
            if not is_orch:
                return True
        elif target.startswith("agent:"):
            if target == f"agent:{name}":
                return True
        elif target == role:
            return True
    return False


def _prompt_line(row: dict) -> str:
    label = ("legacy_permanent / overdue" if row["mode"] == "permanent"
             else f"expires {_parse_utc(row['expires_at']).date()}")
    return f"- [{row['id']} | {label}] {row['text'].strip()}"


def _check_budgets(scope: str, entries: list[dict], candidate: dict, now: datetime) -> None:
    if not _is_active(candidate, now):
        return
    own = [r for r in _owned(scope, entries) if r["id"] != candidate["id"] and _is_active(r, now)]
    own.append(candidate)
    kind = candidate["project"]
    limit = MAX_GLOBAL_RULES if kind == GLOBAL else MAX_PROJECT_RULES
    same = [r for r in own if r["project"] == kind]
    if len(same) > limit:
        raise RuleError(409, f"at most {limit} active {'global' if kind == GLOBAL else 'project'} rules; remove or promote an existing rule")

    root = _norm(ORCHESTRA_SCOPE)
    if kind == GLOBAL:
        globals_ = [r for r in own if r["project"] == GLOBAL]
        scopes = _project_scopes()
    else:
        globals_ = [r for r in (own if scope == root else _read(root))
                    if r["project"] == GLOBAL and _is_active(r, now)]
        scopes = [scope]
    for project_scope in scopes:
        local = [r for r in (own if project_scope == scope else _read(project_scope))
                 if r["project"] == THIS and _is_active(r, now)]
        rows = [*globals_, *local]
        sizes = [len(_prompt_line(r)) + 1 for r in rows]  # 1 for the separator
        overhead = len(_OPEN) + len(_CLOSE) - 1
        if sum(sizes) + overhead <= MAX_BLOCK:
            continue
        # A target is a disjunction over role, agent name and orchestrator status.
        # One representative for each named role/name plus an unmatched one covers
        # every possible recipient, including agents not yet spawned.
        targets = {t for r in rows for t in r["targets"]}
        roles = {t for t in targets if not t.startswith("agent:")} - {"all", "workers", "orchestrators"}
        names = {t[6:] for t in targets if t.startswith("agent:")}
        for role in roles | {""}:
            for name in names | {""}:
                for is_orch in (False, True):
                    identity = dict(role=role, name=name, is_orch=is_orch)
                    if not _applies(candidate, **identity):
                        continue
                    matched = [(r, size) for r, size in zip(rows, sizes) if _applies(r, **identity)]
                    if sum(size for _, size in matched) + overhead > MAX_BLOCK:
                        ids = ", ".join(r["id"] for r, _ in matched if r is not candidate)
                        raise RuleError(409, f"temporary-rules block would exceed {MAX_BLOCK} characters; shorten or remove existing rules: {ids}")


def active_block(*, role: str, is_orch: bool, scope: str, name: str) -> str:
    """Prompt block for one agent; empty when no active rule targets it."""
    try:
        ensure_migrated()
        visible = _visible(scope)
    except Exception as error:
        # Prompt assembly is on every turn's hot path; a broken rules store must not stop turns.
        logger.warning("temporary rules unreadable, prompt built without them: %s", error)
        return ""
    now = _now()
    lines = []
    counts = {THIS: 0, GLOBAL: 0}
    size = len(_OPEN) + len(_CLOSE)
    for fs, row in visible:
        if not _is_active(row, now):
            continue
        kind = row["project"]
        counts[kind] += 1
        if counts[kind] > (MAX_GLOBAL_RULES if kind == GLOBAL else MAX_PROJECT_RULES):
            _warn_once(_path(fs), f"{row['id']}:rule-budget", f"entry {row['id']} exceeds the active rule count; not delivered")
            continue
        if not _applies(row, role=role, is_orch=is_orch, name=name):
            continue
        line = _prompt_line(row)
        addition = len(line) + bool(lines)
        if size + addition > MAX_BLOCK:
            _warn_once(_path(fs), f"{row['id']}:block-budget", f"entry {row['id']} does not fit in the prompt budget; not delivered")
            continue
        lines.append(line)
        size += addition
    return _OPEN + "\n".join(lines) + _CLOSE if lines else ""


def strip_block(prompt: str) -> str:
    return _BLOCK.sub("", prompt)


def with_block(prompt: str, **agent) -> str:
    """Replace the temporary-rules block of an assembled prompt with the current one."""
    prompt = strip_block(prompt)
    block = active_block(**agent)
    return f"{prompt}\n\n{block}" if block else prompt


def fingerprint(**agent) -> str:
    return block_fingerprint(active_block(**agent))


def block_fingerprint(prompt: str) -> str:
    found = _BLOCK.search(prompt)
    return hashlib.md5(found.group(1).encode()).hexdigest()[:8] if found else ""


def current_block(prompt: str) -> str:
    """The `<temporary-rules>` block of an assembled prompt, or "" when it has none."""
    found = _BLOCK.search(prompt or "")
    return found.group(1) if found else ""


def _project_scopes() -> list[str]:
    from app.project_catalog import CatalogError, configured_scopes

    root = _norm(ORCHESTRA_SCOPE)
    scopes = {root} | {_norm(scope) for scope in db.get_session_scopes()}
    try:
        scopes.update(configured_scopes(root))
    except (CatalogError, yaml.YAMLError, OSError, UnicodeError) as error:
        _warn_once(Path(root) / ".orchestra" / "projects.yaml", "catalog", f"could not discover project scopes: {error}")
    return sorted(s for s in scopes if os.path.isabs(s))


def gc_expired() -> int:
    """Commit old dated rules out of clean mainline checkouts; never collect legacy permanent."""
    ensure_migrated()
    cutoff = _now() - GC_GRACE
    total = 0
    for scope in _project_scopes():
        with _lock_for(scope):
            try:
                # Check that a manual edit or a concurrent external commit has
                # not changed the file between selecting victims and Git admission.
                path = _path(scope)
                if not path.is_file():
                    continue
                original = path.read_bytes()
                entries = _read(scope, strict=True)
                expired = {
                    row["id"] for row in _owned(scope, entries)
                    if row["mode"] != "permanent" and _parse_utc(row["expires_at"]) <= cutoff
                }
                if not expired or not _is_repo(scope) or _git_blocker(scope):
                    continue
                clean = _git(scope, "status", "--porcelain", "--untracked-files=normal")
                if clean.returncode or clean.stdout:
                    continue
                if _git(scope, "ls-files", "--error-unmatch", "--", str(RULES_FILE)).returncode:
                    continue
                if path.read_bytes() != original:
                    continue
                _write_and_commit(
                    scope, [r for r in entries if r["id"] not in expired],
                    "temp-rules: gc expired (" + ", ".join(sorted(expired)) + ")",
                )
                total += len(expired)
            except (RuleError, OSError) as error:
                _warn_once(_path(scope), f"gc:{error}", f"expired-rule cleanup skipped: {error}")
    return total


# ── reminder state (the only thing kept in the database) ──

def _state_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS temp_rule_notices (
            scope TEXT NOT NULL, rule_id TEXT NOT NULL, due_at TEXT NOT NULL, notified_at TEXT NOT NULL,
            PRIMARY KEY (scope, rule_id, due_at))"""
    )


    conn.execute(
        """CREATE TABLE IF NOT EXISTS temp_rule_notice_retries (
            scope TEXT NOT NULL, rule_id TEXT NOT NULL, due_at TEXT NOT NULL,
            attempts INTEGER NOT NULL, retry_at TEXT NOT NULL, quarantined INTEGER NOT NULL,
            PRIMARY KEY(scope, rule_id, due_at))"""
    )


def _notice_retry_ready(row: dict) -> bool:
    with db._conn() as conn:
        _state_schema(conn)
        prior = conn.execute(
            "SELECT retry_at,quarantined FROM temp_rule_notice_retries WHERE scope=? AND rule_id=? AND due_at=?",
            (_norm(row["scope"]), row["id"], row["due_at"]),
        ).fetchone()
    return not prior or (not prior[1] and _parse_utc(prior[0]) <= _now())


def _notice_failed(row: dict) -> int:
    key = (_norm(row["scope"]), row["id"], row["due_at"])
    with db._conn() as conn:
        _state_schema(conn)
        prior = conn.execute(
            "SELECT attempts FROM temp_rule_notice_retries WHERE scope=? AND rule_id=? AND due_at=?", key,
        ).fetchone()
        attempts = (prior[0] if prior else 0) + 1
        retry_at = (_now() + timedelta(seconds=(60, 300, 1800)[min(attempts-1, 2)])).isoformat()
        conn.execute("INSERT OR REPLACE INTO temp_rule_notice_retries VALUES(?,?,?,?,?,?)",
                     (*key, attempts, retry_at, int(attempts >= 3)))
    return attempts


def claim_due_notices() -> list[dict]:
    """Legacy review rules whose recent expiry has not been announced yet."""
    now = _now()
    due = []
    with db._conn() as conn:
        _state_schema(conn)
        for scope in _project_scopes():
            for entry in _owned(scope, _read(scope)):
                if entry["mode"] != "review":
                    continue
                deadline = _parse_utc(entry["expires_at"])
                if not now - GC_GRACE < deadline <= now:
                    continue
                due_at = deadline.isoformat()
                seen = conn.execute(
                    "SELECT 1 FROM temp_rule_notices WHERE scope=? AND rule_id=? AND due_at=?",
                    (scope, entry["id"], due_at)).fetchone()
                if not seen:
                    due.append({**_view(entry, scope, now), "scope": scope, "due_at": due_at})
    return due


def mark_notified(scope: str, rule_id: str, due_at: str) -> bool:
    with db._conn() as conn:
        _state_schema(conn)
        cursor = conn.execute(
            "INSERT OR IGNORE INTO temp_rule_notices VALUES(?,?,?,?)",
            (_norm(scope), rule_id, due_at, _now().isoformat()))
        return cursor.rowcount == 1


def notice_text(row: dict) -> str:
    return (
        f"Temporary rule {row['id']} expired ({row['expires_at']}) and is no longer in force "
        f"for project {row['project']}, targets {row['targets']}: «{row['text']}». "
        f"If needed, renew with temp_rule_update (ttl or expires_at), or put durable policy in the project instructions."
    )


def _recipient(row: dict) -> tuple[dict | None, bool]:
    """The live author, else the live orchestrator of the rule's project (Orchestra's for "*")."""
    from app.notify import orchestrator_for_scope

    for session in db.get_all_sessions():
        if (session.get("name") == row["author"] and _norm(session.get("scope")) == row["scope"]
                and session.get("status") != "archived"):
            return session, False
    return orchestrator_for_scope(row["scope"]), True


# Rules already warned about, so the 60 s sweep does not repeat the warning.
_warned_no_recipient: set[tuple[str, str]] = set()


async def notify_due(session_manager) -> int:
    """Send each due notice once; the DB mark survives a restart. Returns notices sent.

    A notice nobody can receive is not marked as sent: it waits for the next sweep.
    """
    from app.events import MessageProvenance

    sent = 0
    for row in claim_due_notices():
        key = (row["scope"], row["id"])
        if not _notice_retry_ready(row):
            continue
        recipient, fallback = _recipient(row)
        if recipient is None:
            if key not in _warned_no_recipient:
                _warned_no_recipient.add(key)
                logger.warning(
                    "temp rule %s: author %s is gone and project %s has no live orchestrator; "
                    "the review notice waits until one exists", row["id"], row["author"], row["scope"])
            continue
        text = notice_text(row)
        if fallback:
            text = f"(Author {row['author']} is no longer active, so you receive this.) {text}"
        try:
            await session_manager.send(
                recipient["id"], text,
                provenance=MessageProvenance(
                    origin="platform", senders=("Orchestra",), subtype="temp_rule", ref=row["id"]),
            )
        except Exception as error:
            attempts = _notice_failed(row)
            logger.warning("temp rule %s: notice failed (%s/3, %s): %s", row["id"], attempts,
                           "quarantined" if attempts >= 3 else "backoff", error)
            continue
        _warned_no_recipient.discard(key)
        mark_notified(row["scope"], row["id"], row["due_at"])
        sent += 1
    return sent


# ── one-time move of the former database table into the files ──

_migration_lock = threading.Lock()
_migrated = False


def ensure_migrated() -> None:
    """Move rules from the legacy `temp_rules` table into the files, once per process.

    Runs from the first prompt assembly, so a rule in force keeps acting without a gap: the
    file is written before the table is renamed, and the same call then reads the file.
    """
    global _migrated
    if _migrated:
        return
    with _migration_lock:
        if _migrated:
            return
        try:
            _migrate_table()
        except Exception as error:
            logger.error("temporary rules: migration from the database table failed: %s", error)
        _migrated = True


def _migrate_table() -> None:
    with db._conn() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='temp_rules'").fetchone():
            return
        rows = [dict(r) for r in conn.execute("SELECT * FROM temp_rules WHERE removed_at IS NULL")]
    now = _now()
    by_scope: dict[str, list[dict]] = {}
    seen_notices = []
    for row in rows:
        mode = ("permanent" if not row["expires_at"]
                else "review" if row["on_expire"] == "notify" else "expires")
        if mode == "expires" and _parse_utc(row["expires_at"]) <= now:
            continue
        if row["project"] == GLOBAL:
            scope, project = _norm(ORCHESTRA_SCOPE), GLOBAL
        elif Path(row["project"]).is_dir():
            scope, project = _norm(row["project"]), THIS
        else:
            logger.warning("temporary rules: rule %s of missing project %s not migrated", row["id"], row["project"])
            continue
        by_scope.setdefault(scope, []).append({
            "id": row["id"], "project": project, "mode": mode,
            "expires_at": _parse_utc(row["expires_at"]).isoformat() if row["expires_at"] else None,
            "targets": json.loads(row["targets"]), "author": row["author_name"],
            "created_at": row["created_at"], "text": row["text"], "reason": row["reason"] or "(migrated; no reason recorded)",
        })
        if mode == "review" and row["notified_at"]:
            seen_notices.append((scope, row["id"], _parse_utc(row["expires_at"]).isoformat(), row["notified_at"]))
    for scope, fresh in by_scope.items():
        with _lock_for(scope):
            entries = _read(scope, strict=True)
            known = {e["id"] for e in entries}
            added = [e for e in fresh if e["id"] not in known]
            if added:
                _write_and_commit(
                    scope, entries + added,
                    "temp-rules: move rules from the database into git (" + ", ".join(e["id"] for e in added) + ")",
                    strict=False)
    with db._conn() as conn:
        _state_schema(conn)
        conn.executemany("INSERT OR IGNORE INTO temp_rule_notices VALUES(?,?,?,?)", seen_notices)
        conn.execute("ALTER TABLE temp_rules RENAME TO temp_rules_moved_to_git")
