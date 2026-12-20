"""Optional, read-only comparison with an acknowledged agentic compact."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

logger = logging.getLogger(__name__)

# Cumulative budgets, measured from scheduling (including cold imports).
_MAX_BYTES = 4 * 1024 * 1024
_SUMMARY_SECONDS = 95
_JUDGE_SECONDS = 115
_TOTAL_SECONDS = 120
_active: asyncio.Task | None = None
_pending: asyncio.Future | None = None


def _enabled() -> bool:
    return os.getenv("ORCHESTRA_COMPACT_SHADOW_ENABLED") == "1"


def _paths(*values: str) -> set[Path]:
    """Keep lexical pins as well as symlink targets and linked checkout owners."""
    from app.publication_secrets import main_checkout

    result = set()
    for value in set(values):
        path = Path(value)
        if not path.is_absolute() or value != value.strip() or ".." in path.parts:
            raise ValueError
        real = path.resolve(strict=True)
        if real == Path("/") or not real.is_dir():
            raise ValueError
        result.update((path, real))
        for parent in (real, *real.parents):
            marker = parent / ".git"
            if marker.is_file() or marker.is_symlink():
                result.add(main_checkout(parent).resolve(strict=True))
                break
            if marker.is_dir():
                break
    return result


def _personal(model: str) -> bool:
    from app import models

    if not model or models.provider_account_for_model(model) or models.claude_profile_for_model(model):
        return False
    spec = models.get_model_spec(models.ALIASES.get(model.lower(), model))
    return spec.provider_account is None and spec.claude_profile is None


def _strict_config(path: Path, keys: set[str]) -> bool:
    # The general loader tolerates unknown top-level fields, null maps and
    # duplicate JSON keys. A typo or a duplicate must not erase a privacy pin.
    def unique(items):
        data = dict(items)
        if len(data) != len(items):
            raise ValueError
        return data

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return not path.is_symlink()
    data = json.loads(raw, object_pairs_hook=unique)
    if (not isinstance(data, dict) or not data.keys() <= keys
            or not all(isinstance(value, dict) for value in data.values())):
        return False
    policies = data.get("scope_policies", {})
    return len({Path(key.strip()).expanduser() for key in policies}) == len(policies)


def allowed(*, scope: str, repo_path: str, model: str) -> bool:
    """Fail closed. This synchronous check must run off the session loop."""
    if not _enabled():
        return False
    try:
        from app import models, provider_accounts

        snapshot = provider_accounts.load_provider_accounts()
        if snapshot.file_broken or snapshot.errors or not _personal(model):
            return False
        if not (_strict_config(snapshot.path, {"accounts", "scope_policies"})
                and _strict_config(snapshot.legacy_path, {"profiles"})):
            return False
        paths = _paths(scope, repo_path)
        for key, policy in snapshot.scope_policies.items():
            if policy.locked or policy.from_last_known_good:
                return False
            if policy.deny_hub:
                for root in (Path(key), Path(key).resolve()):
                    if any(path.is_relative_to(root) for path in paths):
                        return False
        for path in paths:
            models.ensure_spawn_allowed(models.HUB_HELIUM_MODEL, role="worker", scope=str(path))
        return _enabled() and provider_accounts.load_provider_accounts() is snapshot
    except Exception:
        return False


def _safe_content(texts: tuple[str, ...]) -> bool:
    # A permitted project can still quote a different, pinned project or
    # an isolated profile. Reject the entire comparison in that case.
    from app import hub_workspace, provider_accounts

    snapshot = provider_accounts.load_provider_accounts()
    if snapshot.file_broken or snapshot.errors:
        return False
    known = hub_workspace.known_secret_values()
    profiles = [re.compile(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", re.I)
                for name in snapshot.accounts]
    blocked = set()
    for path, policy in snapshot.scope_policies.items():
        if policy.deny_hub or policy.locked:
            blocked.update((path.casefold(), str(Path(path).resolve()).casefold()))
    for text in texts:
        hub_workspace.assert_no_secret(text, known, "compact")
        if any(pattern.search(text) for pattern in profiles):
            return False
        if blocked:
            folded = text.casefold()
            if any(value in folded for value in blocked):
                return False
    return provider_accounts.load_provider_accounts() is snapshot


@dataclass(frozen=True)
class Origin:
    scope: str
    repo_path: str
    cwd: str
    worktree: str | None
    model: str
    previous_models: tuple[str, ...]

    @classmethod
    def snapshot(cls, *, scope, repo_path, cwd, worktree, model, profile, imported, history):
        if profile or imported or not isinstance(history, list):
            return None
        previous = []
        for entry in history:
            if not isinstance(entry, dict) or any(entry.get(key) for key in (
                "profile", "claude_profile", "provider_account", "account_id",
            )):
                return None
            previous.append(entry.get("model"))
        if any(type(s) is not str or not s for s in (scope, repo_path, cwd, model, *previous)):
            return None
        if worktree is not None and type(worktree) is not str:
            return None
        return cls(scope, repo_path, cwd, worktree, model, tuple(previous))

    def authorize(self, *, judge: bool = False, texts: tuple[str, ...] = ()) -> bool:
        try:
            from app import models

            if (self.worktree and self.repo_path == self.cwd == self.worktree
                    and not (Path(self.worktree) / ".git").exists()):
                return False
            for path in {self.repo_path, self.cwd, self.worktree or self.cwd}:
                if not allowed(scope=self.scope, repo_path=path, model=self.model):
                    return False
            if not all(_personal(model) for model in self.previous_models):
                return False
            if judge:
                for path in _paths(self.scope, self.repo_path, self.cwd, self.worktree or self.cwd):
                    models.ensure_spawn_allowed(models.HUB_ASTRA_MODEL, role="worker", scope=str(path))
            return (not texts or _safe_content(texts)) and _enabled()
        except Exception:
            return False


def _within_limit(values) -> bool:
    remaining = _MAX_BYTES
    for value in values:
        if type(value) is not str or len(value) > remaining:
            return False
        remaining -= len(value.encode("utf-8"))
        if remaining < 0:
            return False
    return True


def _sanitize(text: str, known: list[str]) -> str:
    from app import hub_workspace
    from app.secret_mask import _NAMED, mask_secrets
    from app.runtime_history import _AUTH_VALUE, _NAMED_SECRET

    if type(text) is not str or not text.strip():
        raise ValueError
    # The display mask keeps a four-character tail. Never export even that tail.
    value = mask_secrets(hub_workspace.redact_secrets(text, known))
    value = re.sub(r"\[secret (?:pem )?len=\d+(?: tail=.{4})?\]", "[redacted]", value, flags=re.S)
    value = _NAMED.sub("[redacted]", value)
    value = _AUTH_VALUE.sub("[redacted]", value)
    value = _NAMED_SECRET.sub("[redacted]", value)
    value = re.sub(r"(://)[^/\s]+@", r"\1[redacted]@", value)
    if "PRIVATE KEY-----" in value:
        raise ValueError
    hub_workspace.assert_no_secret(value, known, "compact")
    return value


def _prepare(origin: Origin, journal: tuple[tuple[str, str], ...], prod_summary: str):
    from app import hub_workspace

    if (not _within_limit(text for _, text in journal) or not _within_limit((prod_summary,))
            or not origin.authorize()):
        return None
    # Recall aids can detach a credential from its label (for example a
    # hexadecimal password indexed as a commit). Redact it in every file.
    from app.secret_mask import _NAMED

    extra = set()
    for text in (prod_summary, *(text for _, text in journal)):
        for match in _NAMED.finditer(text):
            value = match["dq"] or match["sq"] or match["bare"]
            if value and len(value) >= 7 and not value.startswith("[secret"):
                extra.add(value)
                if len(extra) > 256:
                    return None
    known = sorted(extra.union(hub_workspace.known_secret_values()), key=len, reverse=True)
    files = {}
    for name, text in journal:
        if name not in ("USER_MESSAGES.md", "EXTRACTED_CANDIDATES.md"):
            if not re.fullmatch(r"chunk_\d{3}\.md", name):
                return None
        files[name] = _sanitize(text, known)
    if not {"chunk_001.md", "USER_MESSAGES.md", "EXTRACTED_CANDIDATES.md"} <= files.keys():
        return None
    prod = _sanitize(prod_summary, known)
    if not _safe_content((prod,)):
        return None
    return files, prod


def _clean_summary(text: str) -> str:
    from app import hub_workspace

    if not _within_limit((text,)):
        raise ValueError
    return _sanitize(text, hub_workspace.known_secret_values())


def _record(origin: Origin, expires: float, **result) -> None:
    from app.compact_shadow_store import record

    texts = (origin.scope, origin.repo_path, result["session_id"], result["prod_summary"],
             result["shadow_summary"] or "", *result["files"].values())
    if origin.authorize(texts=texts) and time.monotonic() < expires:
        record(scope=origin.scope, repo_path=origin.repo_path, prod_model=origin.model, **result)


async def _offloop(function, *args, **kwargs):
    # Cancelling an asyncio waiter cannot stop an already running thread.
    # Retain the single slot until that thread actually finishes.
    global _pending
    loop = asyncio.get_running_loop()
    if _pending is not None:
        await asyncio.wait({_pending})
    _pending = loop.run_in_executor(None, contextvars.Context().run, partial(function, *args, **kwargs))
    _pending.add_done_callback(_settled)
    return await asyncio.shield(_pending)


def _settled(future: asyncio.Future) -> None:
    global _pending
    if not future.cancelled():
        future.exception()
    if _pending is future:
        _pending = None


async def _compare(origin, session_id, journal, prod_duration_s, prod_summary, started):
    loop = asyncio.get_running_loop()
    async with asyncio.timeout_at(started + _SUMMARY_SECONDS):
        prepared = await _offloop(_prepare, origin, journal, prod_summary)
    if prepared is None:
        return
    files, prod = prepared
    shadow = error = score = None
    try:
        async with asyncio.timeout_at(started + _SUMMARY_SECONDS):
            from app.compact_shadow_relay import summarize

            authorize = partial(origin.authorize, texts=tuple(files.values()))
            if not await _offloop(authorize):
                return
            raw = await summarize(files.copy(), authorize=authorize)
            shadow = await _offloop(_clean_summary, raw)
    except TimeoutError:
        error = "timeout"
    except Exception:
        error = "failed"
    duration = loop.time() - started
    if shadow is not None:
        try:
            async with asyncio.timeout_at(started + _JUDGE_SECONDS):
                from app.compact_shadow_judge import grade

                authorize = partial(origin.authorize, judge=True, texts=(prod, shadow))
                if await _offloop(authorize):
                    result = await grade(prod, shadow, authorize=authorize)
                    if (type(result) is dict and result.keys() == {"prod", "shadow"}
                            and all(type(n) is int and 0 <= n <= 100 for n in result.values())):
                        score = result.copy()
        except Exception:
            logger.info("compact shadow: judge_unavailable")
    expires = time.monotonic() + (started + _TOTAL_SECONDS - loop.time())
    await _offloop(
        _record, origin, expires, session_id=session_id, prod_duration_s=prod_duration_s, prod_summary=prod,
        shadow_duration_s=duration, shadow_summary=shadow, shadow_error=error, files=files, astra=score,
    )


async def _run(origin, session_id, journal, prod_duration_s, prod_summary, started):
    try:
        async with asyncio.timeout_at(started + _TOTAL_SECONDS):
            await asyncio.sleep(0)
            await _compare(origin, session_id, journal, prod_duration_s, prod_summary, started)
    except Exception:
        logger.info("compact shadow: skipped")


def _finished(task: asyncio.Task) -> None:
    global _active
    if _active is task:
        _active = None


def schedule(
    *, origin: Origin, session_id: str, journal: tuple[tuple[str, str], ...],
    prod_duration_s: float, prod_summary: str,
) -> None:
    """Single event-loop slot, no queue or inherited request/session context."""
    global _active
    if not _enabled() or _pending is not None or (_active is not None and not _active.done()):
        return
    loop = asyncio.get_running_loop()
    run = _run(origin, session_id, journal, prod_duration_s, prod_summary, loop.time())
    try:
        _active = loop.create_task(run, name="compact-shadow", context=contextvars.Context())
    except Exception:
        run.close()
        raise
    _active.add_done_callback(_finished, context=contextvars.Context())
