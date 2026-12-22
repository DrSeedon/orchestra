"""HubBackend — a worker whose model runs on the Relay Hub (BackendLike), V-1008.

One send()/events() pair is one turn. The first turn uploads the worker's worktree (only what
the task needs, no credentials) to a private directory on the hub, registers it as a hub
project and launches a full-access thread there. Every turn ends by importing the hub copy
back into the worktree and committing it on the worker's own branch, so the ordinary
merge_worker path applies. The hub thread has no git remote, token or key: the broker moves
all files.
"""

import asyncio
import contextlib
import dataclasses
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path
from typing import AsyncIterator, Optional
from uuid import uuid4

from app import hub_workspace as hw
from app.antigravity_acp import REQUEST_TOO_LARGE, is_acp_error_banner, is_request_too_large
from app.hub_activity import HubActivityStream
from app.hub_outbox import OUTBOX_NAME, OutboxReport, is_orchestrator_identity, parse_outbox, _request_for, _worktree_head_sha
from app.events import AgentEvent
from app.models import (
    ensure_hub_worker_allowed, hub_worker_context, HUB_SPECIALIST_ROLE, get_model_spec,
    require_persistent_worker, HUB_CLAUDE56_MODELS, HUB_DEFAULT_EFFORT, HUB_NEON_MODEL,
    HUB_OPUS_MODELS, is_effort_override,
    HELIUM_EFFORTS, HELIUM_FAMILY, HUB_HELIUM_MODEL, validate_model_effort,
)
from app.hub_client import HubClient, HubError, _last_assistant_text
from app.usage_contract import AggregateUsage, TurnUsage, current_context

logger = logging.getLogger(__name__)

# Orchestra model id -> (hub provider instance, hub model id). The only place that maps them.
HUB_MODELS: dict[str, tuple[str, str]] = {
    "hub-claude-haiku-5-5": ("claudeAgent", "claude-haiku-5-5"),
    "hub-claude-sonnet-5-5": ("claudeAgent", "claude-sonnet-5-5"),
    "hub-claude-opus-5-5": ("claudeAgent", "claude-opus-5-5"),
    "hub-gpt-6.2-astra": ("codex", "gpt-6.2-astra"),
    "hub-gpt-6.3-astra": ("codex", "gpt-6.3-astra"),
    "hub-gpt-6-luna": ("codex", "gpt-6-luna"),
    "hub-gpt-6.2-sol": ("codex", "gpt-6.2-sol"),
    "hub-gemini-4-argon": ("antigravity", "gemini-4-argon"),
    HUB_NEON_MODEL: ("antigravity", "gemini-4-neon"),
    "hub-gemini-4-carbon": ("antigravity", "gemini-4-carbon"),
    "hub-gemini-4-hydrogen": ("antigravity", "gemini-4-hydrogen"),
    HUB_HELIUM_MODEL: ("antigravity", HELIUM_FAMILY),
    "hub-grok-4.7": ("grok", "grok-4.7"),
}


def _hub_effort(model: str, effort: str | None) -> str | None:
    if effort is None and (model in HUB_OPUS_MODELS or model == HUB_HELIUM_MODEL):
        return HUB_DEFAULT_EFFORT
    return effort


def _t3_model_route(model: str) -> tuple[str, str]:
    if model in HUB_CLAUDE56_MODELS:
        raise ValueError(f"Hub model {model!r} requires the direct Claude relay")
    route = HUB_MODELS.get(model)
    if route is None:
        raise ValueError(f"unknown hub model '{model}'")
    return route


# Live Antigravity ACP models whose family options are not yet in T3's static catalog.
HUB_UNLISTED_EFFORT_OPTIONS: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {
    HUB_MODELS[HUB_NEON_MODEL]: ("reasoningEffort", ("low", "medium", "high", "xhigh")),
    ("antigravity", "gemini-4-hydrogen"): ("reasoningEffort", ("low", "medium", "high", "xhigh")),
    ("antigravity", HELIUM_FAMILY): ("reasoningEffort", HELIUM_EFFORTS),
}
TERMINAL = {"completed", "failed", "interrupted", "cancelled", "rolled_back"}
WAIT_SLICE_MS = 4_000   # also the poll interval of the live activity feed
NO_WORK_RETRIES = 2
# Count UTF-16 units conservatively for the hub's JavaScript message schema.
HUB_MESSAGE_MAX_UNITS = 120_000

PREAMBLE_BASE = (
    "You are a worker on a remote machine. Your current directory is a private copy of a "
    "repository (no .git, no remote). Edit files in place with your normal tools; when you "
    "finish, the platform copies every changed file back and commits it, so do not run git "
    "push/clone/commit, do not look for credentials or tokens (there are none), and do not "
    "create files outside this directory except uv's own cache as described below. "
    "Tests themselves must work offline. End with a concise "
    "report: what you changed, what you ran and its result, anything unfinished.\n\n"
)


OUTBOX_SECTION = (
    "<orchestra-link>\n"
    "## Reaching Orchestra (optional)\n"
    "You have no Orchestra tools. To reach it, append one JSON object per line to "
    f"`{OUTBOX_NAME}` in the root of this copy (not inside `.orchestra/`); the platform runs the lines when your turn "
    "ends. It is not part of your result and no answer arrives during this turn. Only this exists:\n"
    "{send_line}"
    "Nothing else is available from here: the task text already holds everything you need, and "
    "any other line in the file is dropped.\n"
    "</orchestra-link>\n\n"
)


def _specialist_instructions(who) -> str:
    """Legacy specialist role file if present in the pipeline; empty once retired into worker."""
    context = hub_worker_context(who)
    if context["role"] != HUB_SPECIALIST_ROLE:
        return ""
    from app.pipeline import DEFAULT_PIPELINE, prompt_path

    path = prompt_path(context["pipeline"] or DEFAULT_PIPELINE, "roles/specialist.md")
    if not path.is_file():
        return ""
    return path.read_text().rstrip() + "\n\n"


ORCHESTRATOR_PREAMBLE = (
    "<role>\n"
    "## Role: Orchestrator (hub session)\n"
    "You are orchestrator {name} managing project scope `{scope}`.\n"
    "You run on a remote Hub workspace synced with `{scope}` (no `.git` or credentials in this "
    "copy). Delegate coding/testing tasks to child workers via `{outbox}`, review their reports "
    "and changed files, merge/close completed workers, and answer the owner concisely.\n"
    "Do not run `git commit`, `git push` or `git clone` yourself, and never wait in sleep/polling "
    "loops: once you append a command to `{outbox}` and finish your turn, Orchestra executes it "
    "immediately and automatically wakes you on your next turn when a child worker reports back.\n"
    "</role>\n\n"
)

ORCHESTRATOR_OUTBOX_SECTION = (
    "<orchestra-link>\n"
    "## Orchestra Orchestrator Commands (`{outbox}`)\n"
    "You have no native Orchestra MCP tools here. To run Orchestra orchestrator actions, append "
    "one JSON object per line to `./{outbox}` in the workspace root (not inside `.orchestra/`); "
    "Orchestra executes them in order as soon as your turn ends:\n"
    '- `{{"tool":"spawn_worker","args":{{"name":"worker-slug","task":"clear self-contained brief",'
    '"model":"hub-gpt-6.2-sol","role":"worker","base_branch":"main",'
    '"description":"lifecycle=one-shot; short summary","model_reason":""}}}}` '
    "(recommended worker models: `hub-gpt-6.2-sol` / `hub-gpt-6.3-astra` / `hub-gpt-6.2-astra` for Hub Codex, "
    "`hub-gemini-4-neon` / `hub-gemini-4-helium` for Hub Gemini, "
    "or local `gpt-6-luna` with a non-empty `model_reason` for strictly local VPS tasks)\n"
    '- `{{"tool":"send_to_worker","args":{{"worker":"worker-slug","message":"follow-up instructions"}}}}`\n'
    '- `{{"tool":"merge_worker","args":{{"worker":"worker-slug","target_branch":"main"}}}}` '
    "(optional: `expected_head` 40-char SHA, `acceptance_note`)\n"
    '- `{{"tool":"close_worker","args":{{"worker":"worker-slug","reason":"merged and verified","force":false}}}}`\n'
    "Only direct child workers in `{scope}` can be targeted; unknown tools or foreign targets are rejected.\n"
    "</orchestra-link>\n\n"
)


def orchestrator_workers_snapshot(who) -> str:
    """Compact live snapshot of active child workers in `who.scope` before an orchestrator turn."""
    if not is_orchestrator_identity(who):
        return ""
    scope = (getattr(who, "scope", "") or "").rstrip("/")
    orch_name = getattr(who, "name", "") or ""
    orch_id = getattr(who, "session_id", "") or ""
    if not scope:
        return ""
    rows: list[dict] = []
    try:
        import sqlite3
        from app import db

        with db._conn() as conn:
            found = conn.execute(
                "SELECT id, name, status, model, role, branch, worktree_path, parent_name, parent_id "
                "FROM sessions WHERE scope = ? AND status != 'archived' ORDER BY created_at ASC",
                (scope,),
            ).fetchall()
            rows = [
                dict(r) for r in found
                if r["id"] != orch_id
                and not bool(r["role"] == "orchestrator")
                and (r["parent_name"] == orch_name or (orch_id and r["parent_id"] == orch_id))
            ]
    except Exception:
        rows = []
    if not rows:
        body = "Active child workers: (none)"
    else:
        lines = ["Active child workers:"]
        for r in rows[:30]:
            head = _worktree_head_sha(str(r.get("worktree_path") or ""))
            head_part = f" | head={head}" if head else ""
            lines.append(
                f"- {r['name']} | status={r.get('status', '')} | model={r.get('model', '')} "
                f"| role={r.get('role', 'worker')} | branch={r.get('branch') or '-'}{head_part}"
            )
        body = "\n".join(lines)
    return f"<orchestra-workers scope=\"{scope}\">\n{body}\n</orchestra-workers>\n\n"


def _hub_rule_scope(who, context: dict) -> str:
    return getattr(who, "scope", "") or context.get("scope", "")


def _hub_rule_block(who, context: dict) -> str:
    from app.prompting import is_orchestrator_role
    from app.temp_rules import active_block

    scope = _hub_rule_scope(who, context)
    if not scope:
        return ""
    role = getattr(who, "role", "") or context.get("role") or "worker"
    return active_block(role=role, is_orch=is_orchestrator_identity(who) or is_orchestrator_role(role),
                        scope=scope, name=getattr(who, "name", "") or "")


def hub_preamble(who, task_ref: str = "", *, has_link: bool = False, specialist_context=None) -> str:
    """The trimmed prompt a hub model gets: role, task rules, the outbox tools, the report
    contract. It leaves out everything that assumes native MCP tools or the full pipeline."""
    from app.pipeline import DEFAULT_PIPELINE, prompt_path
    from app.prompting import safe_format_prompt

    rules = _hub_rule_block(who, specialist_context or {})
    rules = f"{rules}\n\n" if rules else ""
    if is_orchestrator_identity(who) or (
        isinstance(specialist_context, dict) and specialist_context.get("role") == "orchestrator"
    ):
        name = getattr(who, "name", "") or "orchestrator"
        scope = getattr(who, "scope", "") or (specialist_context or {}).get("scope", "")
        role_block = ORCHESTRATOR_PREAMBLE.format(name=name, scope=scope, outbox=OUTBOX_NAME)
        where = (f"Put any notes, reports or other task artifacts under .orchestra/tasks/{task_ref}/ "
                 "(create it); nowhere else outside the source tree.\n\n") if task_ref else ""
        link = ORCHESTRATOR_OUTBOX_SECTION.format(outbox=OUTBOX_NAME, scope=scope) if has_link else ""
        workers = orchestrator_workers_snapshot(who)
        return f"{role_block}{hw.HUB_UV_INSTRUCTIONS}{where}{link}{workers}{rules}Task:\n"

    parent = getattr(who, "parent_name", "") or ""
    try:
        role = prompt_path(getattr(who, "pipeline", "") or DEFAULT_PIPELINE, "hub/worker.md").read_text()
    except OSError:
        role = ""
    if role:
        role = safe_format_prompt(
            role, worker_name=getattr(who, "name", "") or "worker",
            orchestrator_name=parent or "orchestrator", scope=getattr(who, "scope", ""),
            branch=getattr(who, "branch", "") or "your branch").rstrip() + "\n\n"
    else:
        role = PREAMBLE_BASE
    where = (f"Put any notes, reports or other task artifacts under .orchestra/tasks/{task_ref}/ "
             "(create it); nowhere else outside the source tree.\n\n") if task_ref else ""
    link = ""
    if has_link and parent:
        send = (f'- `{{"tool":"send_message","args":{{"message":"..."}}}}` goes to your orchestrator '
                f'{parent} only; any "to" is ignored\n')
        link = OUTBOX_SECTION.replace("{{", "{").replace("}}", "}").replace("{send_line}", send)
    specialist = _specialist_instructions(who if specialist_context is None else specialist_context)
    return f"{role}{specialist}{hw.HUB_UV_INSTRUCTIONS}{where}{link}{rules}Task:\n"


_slots: asyncio.Semaphore | None = None


def _turn_slots() -> asyncio.Semaphore:
    """The hub is shared by many users: cap our concurrent hub turns (ORCHESTRA_HUB_MAX_THREADS)."""
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(max(1, int(os.environ.get("ORCHESTRA_HUB_MAX_THREADS", "3"))))
    return _slots


def hub_configured() -> str | None:
    """None when hub workers can run; else the exact list of missing settings."""
    missing = []
    if not os.environ.get("ORCHESTRA_HUB_MCP_BASE", "").strip():
        missing.append("ORCHESTRA_HUB_MCP_BASE")
    if not (os.environ.get("ORCHESTRA_HUB_MCP_TOKEN", "").strip()
            or os.environ.get("ORCHESTRA_HUB_MCP_TOKEN_FILE", "").strip()):
        missing.append("ORCHESTRA_HUB_MCP_TOKEN or ORCHESTRA_HUB_MCP_TOKEN_FILE")
    if hw.HubSsh.from_env() is None:
        missing.append("ORCHESTRA_HUB_SSH and ORCHESTRA_HUB_SSH_KEY")
    return ("hub workers are not configured; set " + ", ".join(missing)) if missing else None


_HISTORY = re.compile(r"(<prior-conversation>)(.*?)(</prior-conversation>)", re.S)


class HubProviderLimit(hw.HubWorkspaceError):
    """Provider refused this turn because a usage or rate limit was reached."""


UNKNOWN_SUBMISSION_CODE = "UNKNOWN_SUBMISSION"


class HubUnknownSubmissionError(hw.HubWorkspaceError):
    """Previous Hub T3 submission outcome could not be proven; never blind-resend."""

    code = UNKNOWN_SUBMISSION_CODE

    def __init__(
        self,
        message: str,
        *,
        ws_id: str = "",
        thread_id: str = "",
        turn_id: str = "",
        prompt_sha256: str = "",
        pre_cursor: int = 0,
    ):
        super().__init__(message)
        self.ws_id = ws_id
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.prompt_sha256 = prompt_sha256
        self.pre_cursor = pre_cursor


def _extract_item_text(item: dict) -> str:
    text = item.get("text")
    if isinstance(text, str) and text:
        return text
    content = item.get("content")
    if isinstance(content, list):
        parts = [
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        if parts:
            return "".join(parts)
    return ""


def _is_user_message_item(item: dict) -> bool:
    item_type = str(item.get("type") or "").lower()
    if item_type == "assistant_message":
        return False
    if item_type in {"user_message", "user", "prompt", "input"}:
        return True
    return item.get("role") == "user" or item.get("createdBy") == "user"


def _prompt_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _RunEvidence:
    """Run-scoped evidence; incomplete activity must never authorize replaying work."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.reasons: list[str] = []
        self.limit: str | None = None
        self.request_too_large = False
        self.tool_activity = False
        self.activity_complete = True

    def provider_failure(self, value: object) -> None:
        if is_request_too_large(error=value):
            self.request_too_large = True
            return
        self.failure(value)

    def failure(self, value: object) -> None:
        self.limit = self.limit or _provider_limit(value)
        if isinstance(value, dict):
            for key in ("error", "errorMessage", "lastError", "failureReason", "reason", "message", "code"):
                self.failure(value.get(key))
        elif isinstance(value, list):
            for part in value:
                self.failure(part)
        elif isinstance(value, str) and value.strip() and value not in self.reasons:
            self.reasons.append(value.strip())

    def page(self, page: object) -> None:
        if not isinstance(page, dict):
            return
        # T3 currently returns recentRuns; also accept the runs field our client used.
        for run in (page.get("recentRuns") or []) + (page.get("runs") or []):
            if isinstance(run, dict) and (run.get("runId") or run.get("id")) == self.run_id:
                self.provider_failure(run)
        thread = page.get("thread")
        if (isinstance(thread, dict) and thread.get("latestRunId") == self.run_id
                and thread.get("status") in {"failed", "cancelled", "rolled_back"}):
            self.provider_failure(thread)
        for item in page.get("items") or []:
            if not isinstance(item, dict) or item.get("runId") != self.run_id:
                continue
            kind = str(item.get("type", "")).lower()
            # This broker-generated item is present before the provider starts.
            preparation = ":native-item:workspace-preparation" in str(item.get("itemId", ""))
            if not preparation and any(word in kind for word in (
                    "tool", "command", "file_change", "file_edit", "web_search", "image_generation")):
                self.tool_activity = True
            if item.get("status") == "failed" or "error" in kind:
                if kind in {"error", "provider_error"} and (
                    is_request_too_large(error=item) or is_request_too_large(error=item.get("text"))
                ):
                    self.request_too_large = True
                    continue
                self.failure(item)
                self.failure(item.get("text"))
                self.failure(item.get("title"))

    def description(self) -> str:
        if self.request_too_large:
            return REQUEST_TOO_LARGE
        return "hub reason: " + "; ".join(self.reasons) if self.reasons else "no reason exposed by hub"


def _provider_limit(value: object, *, failed: bool = True) -> str | None:
    """Extract a safe limit category, without forwarding provider account identifiers."""
    if isinstance(value, dict):
        for key in ("error", "errorMessage", "lastError", "failureReason", "message", "code", "status"):
            found = _provider_limit(value.get(key), failed=failed)
            if found:
                return found
        return None
    if not isinstance(value, str):
        return None
    if not failed and not re.search(
        r"^\s*(?:error[: ]|rate[_ -]?limit|usage[_ -]?limit|too many requests|"
        r"you(?:'ve| have) (?:hit|reached)|(?:weekly|5h|5-hour) limit|"
        r"quota (?:exceeded|exhausted))", value, re.I,
    ):
        return None
    if re.search(r"context[_ -]?(?:length[_ -]?)?limit|token[_ -]?limit|max[_ -]?turns", value, re.I):
        return None
    patterns = (
        (r"rate[_ -]?limit|too many requests|\b429\b", "rate limit"),
        (r"weekly.{0,30}limit|limit.{0,30}weekly", "Weekly usage limit"),
        (r"(?:5h|5.hour|five.hour).{0,30}limit", "5h usage limit"),
        (r"usage[_ -]?(?:limit|cap)|quota[_ -]?(?:exceeded|exhausted)|"
         r"insufficient_quota|limit[_ -]?(?:reached|exceeded)|"
         r"you(?:'ve| have) hit your limit", "usage limit"),
    )
    return next((label for pattern, label in patterns if re.search(pattern, value, re.I)), None)


def _workspace_lost(exc: Exception) -> bool:
    """The hub says the project it was asked to start in does not exist (any more)."""
    if isinstance(exc, HubError) and (exc.retryable or exc.invalid_params):
        return False
    text = str(exc).lower()
    return "orchestration_error" in text or "not_found" in text or "not found" in text


def _redact_history(prompt: str, known: list[str]) -> str:
    """The conversation carried over from another runtime is masked, never refused; the rest of
    the prompt is still checked strictly by the caller."""
    return _HISTORY.sub(lambda m: m.group(1) + hw.redact_secrets(m.group(2), known) + m.group(3), prompt)


def _relative(event: AgentEvent, remote_dir: str) -> AgentEvent:
    """Show hub paths as worktree-relative ones: the chat is about the repo, not the hub's layout."""
    if remote_dir and remote_dir in event.content:
        event.content = event.content.replace(remote_dir + "/", "").replace(remote_dir, ".")
    return event


def _branch_task_ref(cwd: str) -> str:
    try:
        branch = subprocess.run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "hub"
    head = branch.split("/")[0]
    return "#" + head[len("task-"):] if head.startswith("task-") else "hub"


class HubBackend:
    def __init__(self, model: str, cwd: str, system_prompt: str = "",
                 resume_session_id: str | None = None, effort: str | None = None,
                 paths: list[str] | None = None, scope: str = "", paths_source=None, bridge=None,
                 pipeline: str = "", role: str = "", task_id: str = "", context_source=None):
        _t3_model_route(model)
        if effort == "persistent":
            require_persistent_worker(model, is_orchestrator=False, role=role)
        validate_model_effort(model, effort)
        self.model = model
        self._effort = _hub_effort(model, effort)
        self._pipeline = pipeline
        self._role = role
        self._task_id = task_id
        self._context_source = context_source
        self._effort_options: dict[tuple[str, str], tuple[str, tuple[str, ...]]] | None = None
        self.cwd = cwd
        self._resume = resume_session_id
        self._paths = paths
        # Live owner of the worker's owned_dirs: they change between turns (set_worker_owned_dirs), and the
        # upload must follow them. `paths` stays as the fixed value for a caller without such an owner.
        self._paths_source = paths_source
        self._bridge = bridge        # hub_outbox.HubBridge: the worker's identity and its outbox executor
        self._scope = scope
        self._state: Optional[hw.WorkspaceState] = None
        self.compact_recovery_phase = ""
        self._deferred_archive_skip: frozenset[str] | None = None
        self._mc: Optional[HubClient] = None
        self._ssh: Optional[hw.HubSsh] = None
        self._pending: Optional[str] = None
        self._turn_active = False
        self._abort = False
        self._run_id: Optional[str] = None
        self._usage_runs: list[str] = []
        self._usage_thread_id: str | None = None
        self._early_steer: list[str] = []
        self._turn_started: float | None = None
        self._prompt_chars = 0
        self._response_chars = 0
        self._sync_changed_files = 0
        self._watch_status = ''
        self._watch_limit: str | None = None
        self._run_evidence: _RunEvidence | None = None
        self._sync_no_work = False
        self._sync_failure = ""
        self._recovering_sync = False
        self._finalizing_turn = False
        self._uv_ready = False
        self.app_session_id: str = ""
        self._attachment_hook = None
        self._reattach_context: dict | None = None
        self._active_turn_id: str = ""
        self._active_prompt_sha256: str = ""
        self._active_pre_cursor: int = 0
        self._active_phase: str = ""

    def set_attachment_hook(self, hook) -> None:
        self._attachment_hook = hook

    def _orchestra_session_id(self) -> str:
        if self.app_session_id:
            return self.app_session_id
        if self._bridge is not None:
            try:
                return str(getattr(self._bridge.identity(), "session_id", "") or "")
            except Exception:
                return ""
        return ""

    def _notify_attachment(self, action: str, *, turn_id: str, phase: str, payload: dict) -> None:
        hook = self._attachment_hook
        if self.compact_recovery_phase or not callable(hook):
            return
        try:
            hook(
                action,
                runtime_kind="hub",
                turn_ref=turn_id,
                phase=phase,
                payload=payload,
            )
        except Exception as exc:
            logger.warning("hub attachment hook (%s) failed: %s", action, exc)

    def _write_sidecar(
        self,
        state: hw.WorkspaceState,
        *,
        turn_id: str,
        phase: str,
        thread_id: str | None = None,
        run_id: str = "",
        prompt_sha256: str = "",
        pre_cursor: int | None = None,
    ) -> dict | None:
        ws_id = str(getattr(state, "ws_id", "") or "")
        eff_thread_id = str(getattr(state, "thread_id", "") or "") if thread_id is None else str(thread_id or "")
        eff_pre_cursor = (
            int(getattr(state, "activity_pos", 0) or 0)
            if pre_cursor is None
            else int(pre_cursor or 0)
        )
        self._active_turn_id = turn_id
        self._active_prompt_sha256 = prompt_sha256
        self._active_pre_cursor = eff_pre_cursor
        self._active_phase = phase
        if not hw._WS_ID.fullmatch(ws_id):
            return None
        record = hw.write_active_run(
            ws_id,
            turn_id=turn_id,
            session_id=self._orchestra_session_id(),
            thread_id=eff_thread_id,
            run_id=run_id,
            phase=phase,
            prompt_sha256=prompt_sha256,
            pre_cursor=eff_pre_cursor,
        )
        self._notify_attachment("upsert", turn_id=turn_id, phase=phase, payload={**record, "ws_id": ws_id})
        return record

    def _clear_sidecar(self, state: hw.WorkspaceState | None, *, turn_id: str = "") -> None:
        ws_id = str(getattr(state, "ws_id", "") or "") if state is not None else ""
        eff_turn_id = turn_id or self._active_turn_id
        self._active_phase = ""
        if hw._WS_ID.fullmatch(ws_id):
            hw.clear_active_run(ws_id)
            self._notify_attachment("clear", turn_id=eff_turn_id, phase="cleared", payload={"ws_id": ws_id})

    @property
    def session_id(self) -> Optional[str]:
        return self._state.ws_id if self._state else self._resume

    def _worker_context(self) -> dict:
        return hub_worker_context(self._context_source()) if self._context_source else {
            "role": self._role, "pipeline": self._pipeline,
            "scope": self._scope, "task_id": self._task_id,
        }

    def _ensure_model_allowed(self, model: str | None = None) -> None:
        target = self.model if model is None else model
        _t3_model_route(target)
        context = self._worker_context()
        ensure_hub_worker_allowed(target, **context)

    def _check_compact_recovery(self, *, starting_turn: bool = False) -> None:
        if self.compact_recovery_phase:
            if self.compact_recovery_phase not in ("scratch", "ack"):
                raise hw.HubWorkspaceError("unknown Hub compact recovery phase")
            if self._resume or self._state is not None or (self._turn_active and not starting_turn):
                raise hw.HubWorkspaceError("Hub compact recovery requires a fresh backend per phase")
        elif self._state is not None and self._state.compact_recovery in ("scratch", "ack"):
            raise hw.HubWorkspaceError("unfinished Hub compact recovery workspace cannot be resumed")

    async def connect(self) -> None:
        self._ensure_model_allowed()
        self._check_compact_recovery()
        problem = hub_configured()
        if problem:
            raise RuntimeError(problem)
        self._ssh = hw.HubSsh.from_env()
        self._state = hw.WorkspaceState.load(self._resume) if self._resume else None
        if (self._resume and hw._WS_ID.match(self._resume) and self._state is None
                and (hw.STATE_DIR / f"{self._resume}.json").exists()):
            raise hw.HubWorkspaceError("Hub resume blocked: persisted workspace record is unreadable")
        if self._state and os.path.realpath(self._state.worktree) != os.path.realpath(self.cwd):
            self._state = None
        self._check_compact_recovery()
        logger.info("HubBackend connected: model=%s workspace=%s", self.model, self.session_id)

    async def _client(self) -> HubClient:
        if self._mc is None:
            client = HubClient.from_env()
            await client.__aenter__()
            self._mc = client
        return self._mc

    async def _model_selection(self, mc: HubClient, model: str,
                               effort: str | None) -> dict:
        instance, hub_model = _t3_model_route(model)
        selection = {"instanceId": instance, "model": hub_model}
        validate_model_effort(model, effort)
        if effort is None:
            return selection
        # These opt-ins require a fresh exact selector even on a resumed thread.
        explicit_level = is_effort_override(model, effort)
        if self._effort_options is None or explicit_level:
            capabilities = await mc.tool_call("orchestrator_capabilities", {})
            if not isinstance(capabilities, dict) or not isinstance(capabilities.get("providers"), list):
                raise ValueError("hub capabilities contain no provider model options")
            options = HUB_UNLISTED_EFFORT_OPTIONS.copy()
            # ACP supports Neon even when the provider's static catalog omits the family.
            neon = HUB_MODELS[HUB_NEON_MODEL]
            if not any(p.get("providerInstanceId") == neon[0] for p in capabilities["providers"]):
                options.pop(neon)
            for provider in capabilities["providers"]:
                for advertised in provider.get("models", []):
                    # A listed family must supply its own selector and levels.
                    key = (provider.get("providerInstanceId"), advertised.get("id"))
                    if key in (neon, HUB_MODELS[HUB_HELIUM_MODEL]):
                        options[key] = ("reasoningEffort", ())
                    for option in advertised.get("options", []):
                        if key == neon and option.get("id") != "reasoningEffort":
                            continue
                        # Codex/Grok use reasoningEffort; Claude advertises effort.
                        if option.get("id") in ("reasoningEffort", "effort") and option.get("type") == "select":
                            options[(provider["providerInstanceId"], advertised["id"])] = (
                                option["id"], tuple(value["id"] for value in option.get("options", [])))
                            break
            self._effort_options = options
        option_id, allowed = self._effort_options.get((instance, hub_model), ("reasoningEffort", ()))
        if explicit_level and option_id != ("effort" if instance == "claudeAgent" else "reasoningEffort"):
            raise ValueError(f"hub model '{model}' has no matching selector for effort '{effort}'")
        if effort not in allowed:
            raise ValueError(
                f"hub model '{model}' does not support effort '{effort}'; "
                f"allowed values: {', '.join(allowed) or '(none advertised)'}")
        selection["options"] = {option_id: effort}
        return selection

    async def send(self, message: str) -> None:
        self._ensure_model_allowed()
        self._check_compact_recovery()
        if self._ssh is None:
            raise RuntimeError("HubBackend not connected")
        if not self._turn_active:
            self._pending = message
            self._abort = False
            self._turn_active = True
            return
        if self._finalizing_turn:
            raise RuntimeError("hub turn is finalizing sync; deferring message to next turn")
        # Mid-turn: steer the running hub thread (it picks the text up between its steps).
        state, run_id = self._state, self._run_id
        if state and state.thread_id and run_id:
            try:
                await hw.check_workspace_file_policy(self._ssh, state)
                mc = await self._client()
                wire = await self._wire_message(mc, state, message)
                await mc.tool_call("t3_thread_send", {
                    "threadId": state.thread_id, "message": wire, "mode": "steer"})
                return
            except HubError as exc:
                if exc.retryable or exc.invalid_params:
                    raise  # Delivery may have succeeded; do not queue the same steer again.
                logger.warning("hub steer failed, queuing instead: %s", exc)
        self._early_steer.append(message)

    async def retarget_model(self, model: str, *, effort: str | None = None) -> None:
        """Switch the hub model of this worker: the workspace stays, and the live hub thread is
        re-configured so its own history is kept. If the hub refuses (e.g. across providers), the
        next turn opens a new thread and says so, instead of failing the switch."""
        _t3_model_route(model)
        if effort == "persistent":
            raise ValueError("persistent mode requires a new worker admission")
        if self._effort == "persistent":
            require_persistent_worker(model, is_orchestrator=False, role=self._role)
        self._ensure_model_allowed(model)
        if self._turn_active:
            raise RuntimeError("cannot retarget a hub worker while a turn is active")
        if self._state is not None:
            await hw.check_workspace_file_policy(self._ssh, self._state)
        from app.hub_pool import require_hub_capacity

        await require_hub_capacity(model)
        scoped = is_effort_override(self.model, self._effort)
        if self._effort == "persistent" or (scoped and model == self.model):
            effort = self._effort
        elif effort is None:
            # A different model's effort is not a default for a recovered Opus thread.
            entering_opus = model in HUB_OPUS_MODELS and model != self.model
            effort = None if scoped or entering_opus else self._effort
            if self._pipeline and self._role:
                from app.pipeline import get_role, resolve_effort
                role = get_role(self._pipeline, self._role)
                if role is not None:
                    effort = resolve_effort(role.effort, model, "hub")
        effort = _hub_effort(model, effort)
        state = self._state
        mc = await self._client() if effort is not None or (state and state.thread_id) else None
        # Validation errors must propagate, not trigger the new-thread fallback.
        selection = await self._model_selection(mc, model, effort)
        if state and state.thread_id:
            try:
                await mc.tool_call("t3_thread_configure", {
                    "threadId": state.thread_id,
                    "modelSelection": selection})
            except HubError as exc:
                if exc.retryable or exc.invalid_params or is_effort_override(model, effort):
                    raise
                logger.warning("hub thread re-configure refused (%s); next turn starts a new thread", exc)
                state.thread_id = ""
                state.save()
                self._early_steer.append(
                    "[Note: the model was changed and the earlier hub conversation is not available "
                    "to you; the files in this directory contain the work done so far.]")
        self.model = model
        self._effort = effort

    async def interrupt(self) -> None:
        self._abort = True
        state = self._state
        if state and state.thread_id:
            with contextlib.suppress(Exception):
                await (await self._client()).tool_call(
                    "t3_thread_interrupt", {"threadId": state.thread_id, "reason": "interrupted by Orchestra"})

    async def disconnect(self) -> None:
        # The hub workspace survives a reconnect/hibernate; ordinary close archives it without deleting history.
        self._abort = True
        self._turn_active = False
        if self._mc is not None:
            with contextlib.suppress(Exception):
                await self._mc.__aexit__(None, None, None)
            self._mc = None

    async def reconnect(self) -> None:
        self._ensure_model_allowed()
        await self.disconnect()
        await self.connect()

    # ── turn & reattach ──

    def can_reattach(self, attachment: dict | None = None) -> dict | None:
        """Inspect persisted active-run sidecar for this Hub workspace without side effects."""
        ws_id = (self._state.ws_id if self._state is not None else "") or self._resume or ""
        if not ws_id and isinstance(attachment, dict):
            payload = attachment.get("payload") if isinstance(attachment.get("payload"), dict) else {}
            ws_id = str(payload.get("ws_id") or attachment.get("ws_id") or "")
        if not hw._WS_ID.fullmatch(ws_id or ""):
            return None
        state = hw.WorkspaceState.load(ws_id)
        if self.compact_recovery_phase or (state and state.compact_recovery in ("scratch", "ack")):
            return None
        sidecar = hw.read_active_run(ws_id)
        if sidecar is None:
            return None
        return {**sidecar, "ws_id": ws_id}

    async def _correlate_may_have_sent(
        self,
        mc: HubClient,
        sidecar: dict,
        *,
        timeout_s: float = 3.0,
    ) -> tuple[str | None, str]:
        """Bounded correlation on the exclusive thread for a `may_have_sent` crash without `run_id`.

        Returns `(adopted_run_id, reason)`. Only returns a run_id when a user message
        after `pre_cursor` matches `prompt_sha256` and links unambiguously to exactly one run.
        """
        thread_id = str(sidecar.get("thread_id") or "").strip()
        prompt_sha = str(sidecar.get("prompt_sha256") or "").strip()
        pre_cursor = int(sidecar.get("pre_cursor") or 0)
        if not thread_id:
            return None, "missing thread_id for may_have_sent correlation"
        if not prompt_sha:
            return None, "missing prompt_sha256 for may_have_sent correlation"

        def _collect_from_page(page: object, *, allow_unpositioned: bool) -> tuple[set[str], bool]:
            if not isinstance(page, dict):
                return set(), False
            runs = [
                run for run in ((page.get("recentRuns") or []) + (page.get("runs") or []))
                if isinstance(run, dict)
            ]
            run_by_msg_id: dict[str, set[str]] = {}
            run_status_by_id: dict[str, str] = {}
            for run in runs:
                rid = str(run.get("runId") or run.get("id") or "").strip()
                if not rid:
                    continue
                run_status_by_id[rid] = str(run.get("status") or "").lower()
                for key in ("userMessageId", "messageId", "inputMessageId", "promptItemId"):
                    mid = str(run.get(key) or "").strip()
                    if mid:
                        run_by_msg_id.setdefault(mid, set()).add(rid)
            items = page.get("items", page.get("messages", []))
            if isinstance(items, dict):
                items = items.get("items", [])
            if not isinstance(items, list):
                return set(), False
            candidates: set[str] = set()
            matched_unlinked = False
            thread_info = page.get("thread") if isinstance(page.get("thread"), dict) else {}
            latest_run_id = str(thread_info.get("latestRunId") or "").strip()
            thread_status = str(thread_info.get("status") or "").lower()
            for item in items:
                if not isinstance(item, dict) or not _is_user_message_item(item):
                    continue
                pos_raw = item.get("position")
                if pos_raw is not None:
                    try:
                        if pre_cursor > 0 and int(pos_raw) <= pre_cursor:
                            continue
                    except (TypeError, ValueError):
                        continue
                item_sha = str(item.get("promptSha256") or item.get("sha256") or "").strip()
                if not item_sha:
                    text = _extract_item_text(item)
                    if not text:
                        continue
                    item_sha = _prompt_sha256(text)
                if item_sha != prompt_sha:
                    continue
                linked: set[str] = set()
                for key in ("runId", "triggeredRunId", "turnRunId"):
                    rid = str(item.get(key) or "").strip()
                    if rid:
                        linked.add(rid)
                for key in ("itemId", "id", "messageId"):
                    mid = str(item.get(key) or "").strip()
                    if mid and mid in run_by_msg_id:
                        linked.update(run_by_msg_id[mid])
                if not linked:
                    matched_unlinked = True
                    continue
                if pos_raw is None and pre_cursor > 0 and not allow_unpositioned:
                    # Without a position cursor on an existing thread, only trust a run
                    # that is still non-terminal; terminal runs could belong to an earlier turn.
                    active_linked = {
                        rid for rid in linked
                        if (run_status_by_id.get(rid) and run_status_by_id[rid] not in TERMINAL)
                        or (rid == latest_run_id and thread_status and thread_status not in TERMINAL)
                    }
                    if not active_linked:
                        continue
                    linked = active_linked
                candidates.update(linked)
            return candidates, matched_unlinked

        matched_runs: set[str] = set()
        saw_unlinked_match = False
        try:
            async with asyncio.timeout(max(0.05, float(timeout_s))):
                activity_args: dict[str, object] = {
                    "threadId": thread_id, "view": "activity", "limit": 100, "maxCharsPerItem": 6000,
                }
                if pre_cursor > 0:
                    activity_args["afterPosition"] = pre_cursor
                try:
                    activity_page = await mc.tool_call("t3_thread_read", activity_args)
                    found, unlinked = _collect_from_page(activity_page, allow_unpositioned=True)
                    matched_runs.update(found)
                    saw_unlinked_match = saw_unlinked_match or unlinked
                except HubError:
                    activity_page = None
                if not matched_runs:
                    messages_page = await mc.tool_call("t3_thread_read", {
                        "threadId": thread_id, "view": "messages", "limit": 100,
                    })
                    found, unlinked = _collect_from_page(
                        messages_page, allow_unpositioned=(pre_cursor == 0),
                    )
                    matched_runs.update(found)
                    saw_unlinked_match = saw_unlinked_match or unlinked
        except TimeoutError:
            return None, f"correlation timed out after {timeout_s:.1f}s"
        except HubError as exc:
            return None, f"correlation read failed: {exc}"

        if len(matched_runs) == 1:
            return next(iter(matched_runs)), "correlated_unique_run"
        if len(matched_runs) > 1:
            return None, f"ambiguous correlation: {len(matched_runs)} candidate runs"
        if saw_unlinked_match:
            return None, "matched prompt in t3_thread_read without runId linkage"
        return None, "no matching user message found after pre_cursor"

    async def reattach_active_run(
        self,
        *,
        sidecar: dict | None = None,
        probe_timeout_s: float = 3.0,
    ) -> dict:
        """Safely reconcile/reattach an interrupted Hub T3 turn from its active-run sidecar.

        - `prepared`: crash before send -> clears sidecar cleanly (0 resends).
        - `may_have_sent` without `run_id`: runs bounded correlation; adopts unique match or
          escalates `UNKNOWN_SUBMISSION` (0 blind resends / relaunches).
        - `watching` / `finalizing` with `run_id`: probes via `t3_thread_wait(timeoutMs=0)` and
          arms `events()` to finish watching + final sync (NEVER calls `t3_thread_send`).
        """
        self._ensure_model_allowed()
        if self._ssh is None:
            self._ssh = hw.HubSsh.from_env()
        ws_id = ""
        if isinstance(sidecar, dict):
            ws_id = str(sidecar.get("ws_id") or "")
        if not ws_id and self._state is not None:
            ws_id = self._state.ws_id
        if not ws_id and self._resume:
            ws_id = self._resume
        persisted = hw.WorkspaceState.load(ws_id)
        if self.compact_recovery_phase or (persisted and persisted.compact_recovery in ("scratch", "ack")):
            return {"reattached": False, "status": "absent", "ws_id": ws_id}
        if self._state is None and hw._WS_ID.fullmatch(ws_id or ""):
            self._state = persisted

        disk_sidecar = hw.read_active_run(ws_id) if hw._WS_ID.fullmatch(ws_id or "") else None
        if disk_sidecar is not None:
            active = {**disk_sidecar, "ws_id": ws_id}
        elif isinstance(sidecar, dict) and sidecar.get("phase") == "unknown_submission":
            return {
                "reattached": False,
                "status": "unknown_submission",
                "code": UNKNOWN_SUBMISSION_CODE,
                "phase": "unknown_submission",
                "ws_id": ws_id,
                "turn_id": str(sidecar.get("turn_id") or ""),
                "thread_id": str(sidecar.get("thread_id") or ""),
                "run_id": "",
                "reason": "submission already escalated as UNKNOWN_SUBMISSION",
            }
        elif isinstance(sidecar, dict) and sidecar.get("phase") in hw.ACTIVE_RUN_PHASES:
            active = {**sidecar, "ws_id": ws_id}
        else:
            return {"reattached": False, "status": "absent", "ws_id": ws_id}

        phase = str(active.get("phase") or "")
        turn_id = str(active.get("turn_id") or "")
        thread_id = str(active.get("thread_id") or (self._state.thread_id if self._state else "") or "")
        run_id = str(active.get("run_id") or "")
        prompt_sha256 = str(active.get("prompt_sha256") or "")
        pre_cursor = int(active.get("pre_cursor") or 0)

        if phase == "prepared":
            if hw._WS_ID.fullmatch(ws_id or ""):
                hw.clear_active_run(ws_id)
                self._notify_attachment("clear", turn_id=turn_id, phase="cleared", payload={"ws_id": ws_id})
            return {
                "reattached": False,
                "status": "not_submitted",
                "phase": "prepared",
                "ws_id": ws_id,
                "turn_id": turn_id,
                "thread_id": thread_id,
                "run_id": "",
            }

        adopted = False
        mc = await self._client()
        if phase == "may_have_sent" and not run_id:
            adopted_run_id, reason = await self._correlate_may_have_sent(
                mc, active, timeout_s=probe_timeout_s,
            )
            if not adopted_run_id:
                return {
                    "reattached": False,
                    "status": "unknown_submission",
                    "code": UNKNOWN_SUBMISSION_CODE,
                    "phase": "may_have_sent",
                    "ws_id": ws_id,
                    "turn_id": turn_id,
                    "thread_id": thread_id,
                    "run_id": "",
                    "reason": reason,
                }
            run_id = adopted_run_id
            phase = "watching"
            adopted = True
            if self._state is not None:
                self._write_sidecar(
                    self._state,
                    turn_id=turn_id,
                    phase="watching",
                    thread_id=thread_id,
                    run_id=run_id,
                    prompt_sha256=prompt_sha256,
                    pre_cursor=pre_cursor,
                )
            elif hw._WS_ID.fullmatch(ws_id or ""):
                rec = hw.write_active_run(
                    ws_id,
                    turn_id=turn_id,
                    session_id=self._orchestra_session_id(),
                    thread_id=thread_id,
                    run_id=run_id,
                    phase="watching",
                    prompt_sha256=prompt_sha256,
                    pre_cursor=pre_cursor,
                )
                self._notify_attachment("upsert", turn_id=turn_id, phase="watching", payload={**rec, "ws_id": ws_id})

        if phase not in ("watching", "finalizing") or not run_id or not thread_id:
            return {
                "reattached": False,
                "status": "unknown_submission",
                "code": UNKNOWN_SUBMISSION_CODE,
                "phase": phase,
                "ws_id": ws_id,
                "turn_id": turn_id,
                "thread_id": thread_id,
                "run_id": run_id,
                "reason": "incomplete sidecar metadata for Hub reattach",
            }

        waited = None
        remote_status = ""
        remote_terminal = phase == "finalizing"
        try:
            async with asyncio.timeout(max(0.05, float(probe_timeout_s))):
                waited = await mc.tool_call("t3_thread_wait", {
                    "threadId": thread_id, "runId": run_id, "timeoutMs": 0,
                })
            if isinstance(waited, dict):
                remote_status = str(waited.get("status") or "")
                status_limit = _provider_limit(remote_status)
                remote_terminal = (
                    phase == "finalizing"
                    or (not waited.get("timedOut") and (remote_status in TERMINAL or status_limit is not None))
                )
        except TimeoutError:
            return {
                "reattached": False,
                "status": "retry_later",
                "phase": phase,
                "ws_id": ws_id,
                "turn_id": turn_id,
                "thread_id": thread_id,
                "run_id": run_id,
                "error": f"t3_thread_wait probe timed out after {probe_timeout_s:.1f}s",
            }
        except HubError as exc:
            if phase == "finalizing" and self._state is not None and self._state.pending_sync:
                remote_status = str(self._state.pending_sync.get("provider_status") or "completed")
                remote_terminal = True
            else:
                return {
                    "reattached": False,
                    "status": "retry_later" if exc.retryable else "failed",
                    "phase": phase,
                    "ws_id": ws_id,
                    "turn_id": turn_id,
                    "thread_id": thread_id,
                    "run_id": run_id,
                    "error": str(exc),
                }

        self._abort = False
        self._pending = None
        self._turn_active = True
        self._run_id = run_id
        self._finalizing_turn = phase == "finalizing"
        self._active_turn_id = turn_id
        self._active_prompt_sha256 = prompt_sha256
        self._active_pre_cursor = pre_cursor
        self._active_phase = phase
        self._reattach_context = {
            "ws_id": ws_id,
            "turn_id": turn_id,
            "thread_id": thread_id,
            "run_id": run_id,
            "phase": phase,
            "prompt_sha256": prompt_sha256,
            "pre_cursor": pre_cursor,
            "remote_status": remote_status,
            "remote_terminal": remote_terminal,
            "waited": waited,
        }
        return {
            "reattached": True,
            "status": "reattached",
            "adopted": adopted,
            "phase": phase,
            "ws_id": ws_id,
            "turn_id": turn_id,
            "thread_id": thread_id,
            "run_id": run_id,
            "remote_status": remote_status,
            "remote_terminal": remote_terminal,
        }

    async def events(self) -> AsyncIterator[AgentEvent]:
        if not self._turn_active or self._ssh is None or (self._pending is None and self._reattach_context is None):
            return
        self._ensure_model_allowed()
        reattach_ctx, self._reattach_context = self._reattach_context, None
        message, self._pending = self._pending, None
        self._turn_started = time.perf_counter() if reattach_ctx is None else None
        self._usage_runs = []
        self._usage_thread_id = None
        self._prompt_chars = 0
        self._response_chars = 0
        self._sync_changed_files = 0
        self._deferred_archive_skip = None
        ok, stop_reason, detail = True, "end_turn", ""
        reply = ""
        segment = []
        try:
            turn_iter = (
                self._run_reattached_turn(reattach_ctx)
                if reattach_ctx is not None
                else self._run_turn(message)
            )
            async for event in turn_iter:
                if event.type == "text":
                    self._response_chars += len(event.content)
                    reply = event.content
                    segment.append(reply)
                elif event.type in {"tool_use", "tool_update", "tool_result"}:
                    segment.clear()
                yield event
        except asyncio.CancelledError:
            self._turn_active = False
            raise
        except (hw.HubWorkspaceError, HubError, ValueError, OSError) as exc:
            if isinstance(exc, HubError) and is_request_too_large(error=exc):
                ok, stop_reason = False, REQUEST_TOO_LARGE
            else:
                limit = str(exc) if isinstance(exc, HubProviderLimit) else _provider_limit(str(exc))
                ok, stop_reason, detail = False, "hub_provider_limit" if limit else "hub_error", str(exc)
                if limit:
                    from app.hub_pool import alternative_model, provider_for_model

                    detail = (f"Hub {provider_for_model(self.model) or 'provider'} {limit}; "
                              f"use model='{alternative_model(self.model)}' only; "
                              "if Sol is unavailable, report the blocker or wait (no fallback)")
                    if self._bridge is not None and not self.compact_recovery_phase:
                        try:
                            report = await self._bridge.run([
                                {"tool": "send_message", "args": {"message": detail}}])
                            if report.dropped:
                                detail += "; parent notification failed"
                        except Exception:
                            logger.exception("hub limit parent notification failed")
                            detail += "; parent notification failed"
                yield AgentEvent("error", f"Hub worker turn failed: {detail}",
                                 metadata={"hub_provider_limit": bool(limit)})
        finally:
            self._finalizing_turn = False
            self._turn_active = False
        ended = time.perf_counter()
        telemetry = None
        if self._usage_runs and self._usage_thread_id:
            self._turn_active = self._finalizing_turn = True
            try:
                telemetry = await hw.read_hub_turn_usage(self._ssh, self._usage_thread_id, self._usage_runs)
            finally:
                self._turn_active = self._finalizing_turn = False
        if self._abort:
            ok, stop_reason = False, "interrupted"
        elif ok and HUB_MODELS[self.model][0] == "antigravity":
            if is_request_too_large(banner="".join(segment)):
                ok, stop_reason = False, REQUEST_TOO_LARGE
            elif is_acp_error_banner(reply):
                ok, stop_reason = False, "provider_error"
        if ok and self._state is not None:
            if self.compact_recovery_phase == "ack":
                self._state.compact_recovery = "acknowledged"
                try:
                    self._state.save()
                except OSError as exc:
                    self._state.compact_recovery = "ack"
                    ok, stop_reason, detail = False, "hub_error", str(exc)
                    yield AgentEvent("error", f"Hub compact acknowledgement could not be saved: {exc}")
                else:
                    self._resume = self._state.ws_id
            elif self._deferred_archive_skip is not None:
                # The provider and sync have already succeeded. Retain the deferral
                # when cleanup needs another attempt; never replay the user request.
                self._turn_active = self._finalizing_turn = True
                try:
                    await archive_for_worktree(
                        self.cwd, keep_ws_id=self._state.ws_id, ssh=self._ssh, mc=await self._client(),
                        skip=self._deferred_archive_skip)
                    if self._state.compact_recovery == "acknowledged":
                        dataclasses.replace(self._state, compact_recovery="").save()
                        self._state.compact_recovery = ""
                except (hw.HubWorkspaceError, HubError, OSError) as exc:
                    yield AgentEvent("status", f"hub: deferred workspace archive pending: {exc}")
                finally:
                    self._turn_active = self._finalizing_turn = False
        yield self._turn_end(ok, stop_reason, detail, telemetry, ended=ended)

    async def _run_reattached_turn(self, ctx: dict) -> AsyncIterator[AgentEvent]:
        """Finish watching and syncing an already-submitted Hub T3 run without ever re-sending."""
        self._ensure_model_allowed()
        ssh = self._ssh
        assert ssh is not None
        mc = await self._client()
        root = Path(self.cwd)
        ws_id = str(ctx.get("ws_id") or "")
        state = self._state
        if state is None and hw._WS_ID.fullmatch(ws_id):
            state = self._state = hw.WorkspaceState.load(ws_id)
        if state is None:
            raise hw.HubWorkspaceError(f"Hub reattach failed: workspace record {ws_id or '(unknown)'} is unavailable")
        if state.compact_recovery in ("scratch", "ack"):
            raise hw.HubWorkspaceError("unfinished Hub compact recovery workspace cannot be resumed")
        if state.compact_recovery == "acknowledged":
            self._deferred_archive_skip = frozenset(self._quarantine(
                hw.project_options(self._scope), hw.states_for_worktree(self.cwd)))
        thread_id = str(ctx.get("thread_id") or state.thread_id or "")
        run_id = str(ctx.get("run_id") or "")
        turn_id = str(ctx.get("turn_id") or "")
        phase = str(ctx.get("phase") or "watching")
        prompt_sha256 = str(ctx.get("prompt_sha256") or "")
        if not thread_id or not run_id:
            raise HubUnknownSubmissionError(
                "Hub reattach missing thread_id or run_id",
                ws_id=state.ws_id, thread_id=thread_id, turn_id=turn_id,
            )

        self._watch_limit = None
        self._run_id = run_id
        self._usage_thread_id = thread_id
        self._usage_runs.append(run_id)
        evidence = self._run_evidence = _RunEvidence(run_id)
        stream = HubActivityStream(run_id, state.activity_pos or None)
        scratch = hw.local_scratch()
        try:
            async with _turn_slots():
                if phase == "watching" and not ctx.get("remote_terminal"):
                    async for event in self._watch(mc, thread_id, run_id, stream):
                        yield _relative(event, state.remote_dir)
                    status = self._watch_status
                else:
                    waited = ctx.get("waited")
                    status = (
                        str(ctx.get("remote_status") or "")
                        or (str(state.pending_sync.get("provider_status") or "") if state.pending_sync else "")
                        or "completed"
                    )
                    self._watch_status = status
                    if waited is not None:
                        evidence.provider_failure(waited)
                        self._watch_limit = self._watch_limit or _provider_limit(status) or _provider_limit(waited)
                    if phase != "finalizing":
                        for event in await self._poll(mc, thread_id, stream):
                            yield _relative(event, state.remote_dir)

                reply = ""
                try:
                    reply = await self._read_reply(mc, thread_id, run_id)
                except HubError:
                    if not (phase == "finalizing" and state.pending_sync):
                        raise
                for event in stream.finish(reply):
                    yield _relative(event, state.remote_dir)
                state.activity_pos = stream.cursor or 0
                state.save()
                self._run_id = None
                self._finalizing_turn = True
                self._sync_no_work = False
                self._write_sidecar(
                    state,
                    turn_id=turn_id,
                    phase="finalizing",
                    thread_id=thread_id,
                    run_id=run_id,
                    prompt_sha256=prompt_sha256,
                    pre_cursor=state.activity_pos,
                )
                sync_error = None
                try:
                    sync = await self._sync_back(ssh, state, root, scratch)
                    sync_error = self._sync_failure or None
                except (hw.HubWorkspaceError, OSError, tarfile.TarError) as exc:
                    sync = f"[hub sync FAILED: {exc}] the hub copy {state.ws_id} is kept for a retry"
                    sync_error = sync
                failure = f"hub thread ended with status {status}; {evidence.description()}"
                text = reply or f"(hub thread ended with status {status} without a reply)"
                if not reply and status in {"failed", "cancelled", "rolled_back"}:
                    text += f"\n{evidence.description()}"
                for outbox_ev in getattr(self, "_pending_outbox_events", []):
                    yield outbox_ev
                self._pending_outbox_events = []
                yield AgentEvent("text", text)
                if sync and sync.strip():
                    yield AgentEvent("status", sync.strip())
                if status == "failed" and (evidence.request_too_large or is_request_too_large(banner=reply)):
                    if not sync_error:
                        self._clear_sidecar(state, turn_id=turn_id)
                    raise HubError("HTTP 413", invalid_params=True)
                limit = self._watch_limit or evidence.limit or _provider_limit(reply, failed=status == "failed")
                if not sync_error:
                    self._clear_sidecar(state, turn_id=turn_id)
                if limit:
                    raise HubProviderLimit(limit)
                if sync_error:
                    raise hw.HubWorkspaceError(sync_error)
                if status in {"failed", "cancelled", "interrupted", "rolled_back"}:
                    raise hw.HubWorkspaceError(failure)
        finally:
            self._run_id = None
            hw.rmtree_quiet(scratch)

    async def _run_turn(self, message: str) -> AsyncIterator[AgentEvent]:
        from app.hub_pool import require_hub_capacity
        from app.quota_gate import QuotaGateError

        self._ensure_model_allowed()
        self._check_compact_recovery(starting_turn=True)
        recovery_phase = self.compact_recovery_phase
        # Check retained evidence before replacing a released record or cleaning
        # up an older workspace. A new thread must not erase the incident trail.
        options = hw.project_options(self._scope)
        retained = hw.states_for_worktree(self.cwd)
        quarantined = self._quarantine(options, retained)
        try:
            warning = await require_hub_capacity(self.model)
        except QuotaGateError as exc:
            raise hw.HubWorkspaceError(str(exc)) from exc
        if warning:
            yield AgentEvent("status", warning)
        self._watch_limit = None
        mc = await self._client()
        ssh = self._ssh
        assert ssh is not None
        for previous in retained:
            if previous.remote_dir and previous.ws_id not in quarantined:
                try:
                    await hw.check_workspace_file_policy(ssh, previous)
                except hw.HubFilePolicyError:
                    if not self._may_quarantine(options, previous):
                        raise
                    quarantined.add(previous.ws_id)
        if self._state is not None and self._state.ws_id in quarantined:
            self._state = None   # never resume a refused record or its thread
        known = hw.known_secret_values([getattr(mc, "_token", "")])
        root = Path(self.cwd)
        state = self._state
        persisted = hw.WorkspaceState.load(state.ws_id) if state is not None else None
        if state is not None and state.path().exists() and persisted is None:
            raise hw.HubWorkspaceError("Hub resume blocked: persisted workspace record is unreadable")
        if state is not None and (not state.path().exists() or persisted.archived):
            # A closed generation must never be resumed by a stale backend. Its
            # record and remote history remain available for provenance.
            logger.info("hub workspace %s closed; starting a new generation", state.ws_id)
            state = self._state = None
        if state is None or not state.remote_dir:
            state = hw.WorkspaceState(
                ws_id=hw.WorkspaceState.new_id(), worktree=str(root.resolve()), remote_dir="",
                compact_recovery=recovery_phase)
            if recovery_phase and os.path.lexists(state.path()):
                raise hw.HubWorkspaceError("Hub compact recovery workspace id already exists")
            state.remote_dir = await ssh.dir_for(state.ws_id)
            if recovery_phase or quarantined or options.clean_start:
                await ssh.assert_fresh_target(state.remote_dir)
            if quarantined or options.clean_start:
                # Owner-requested clean start: a new generation that never reads the warm base, beside
                # untouched records (if any). Also a brand-new worktree with only a poisoned base.
                state.clean_start, state.clean_start_of = True, sorted(quarantined)
                yield AgentEvent("status", "hub: clean start - a new workspace is created; earlier "
                                           "records and the persistent base are not reused or touched")
            self._state = state
            state.save()   # before any Hub write, retaining provenance across a crash
        if not recovery_phase:
            if any(old.compact_recovery == "acknowledged" and not old.archived for old in retained):
                self._deferred_archive_skip = frozenset(quarantined)
            else:
                await archive_for_worktree(self.cwd, keep_ws_id=state.ws_id, ssh=ssh, mc=mc,
                                           skip=frozenset(quarantined))
        # A record exists from the first attempt on, but the workspace only from the first upload that
        # reached the hub: a turn that failed before it (e.g. tree too large) must retry as a first upload.
        fresh = not (state.uploaded or state.manifest)
        state.paths = self._current_paths(state)
        if state.clean_start:
            # Never the warm base (it descends from the contaminated copy), and always an explicit scope.
            options = dataclasses.replace(options, persistent=False)
        hw.require_scope(state.paths, options)
        if recovery_phase:
            options = dataclasses.replace(options, persistent=False)
        if state.pending_sync:
            recovery = hw.local_scratch()
            self._recovering_sync = True
            try:
                yield AgentEvent("status", await self._sync_back(ssh, state, root, recovery))
                if self._sync_failure:
                    raise hw.HubWorkspaceError(self._sync_failure)
            finally:
                self._recovering_sync = False
                hw.rmtree_quiet(recovery)
        if self._bridge is not None and not recovery_phase:
            identity = self._bridge.identity()
            if identity.base_branch:
                note = await asyncio.to_thread(hw.refresh_source, root, identity.branch, identity.base_branch)
                if note:
                    yield AgentEvent("status", note)
        if recovery_phase == "scratch":
            state.input_manifest = {}
            plan = hw.UploadPlan()
        else:
            plan = await asyncio.to_thread(hw.plan_upload, root, state.paths or None, known, options)
        yield AgentEvent("status", self._upload_note(fresh, plan))
        scratch = hw.local_scratch()
        try:
            for note in await self._provision(mc, ssh, root, state, plan, options, fresh, scratch):
                yield AgentEvent("status", note)
            steer_count = len(self._early_steer)
            first = not state.thread_id
            prompt = message if recovery_phase == "scratch" else self._prompt(message, first=first)
            self._prompt_chars += len(prompt)
            turn_id = f"hubturn-{uuid4().hex[:16]}"
            async with _turn_slots():
                try:
                    await hw.check_workspace_file_policy(ssh, state)
                    run_id = await self._start(mc, state, prompt, turn_id=turn_id)
                except HubError as exc:
                    if recovery_phase or not _workspace_lost(exc):
                        raise
                    # The hub project (or its copy) no longer exists: build the workspace again, once.
                    logger.warning("hub refused to start in %s (%s); recreating the project and re-uploading",
                                   state.ws_id, exc)
                    yield AgentEvent("status", "hub: the project is gone on the hub; recreating it and "
                                               "uploading again")
                    first_prompt = prompt if first else self._preamble() + prompt
                    state.project_id = state.thread_id = ""
                    state.manifest, state.hub_made, state.uploaded = {}, [], False
                    await ssh.remove(state.remote_dir)
                    plan = await asyncio.to_thread(hw.plan_upload, root, state.paths or None, known, options)
                    for note in await self._provision(mc, ssh, root, state, plan, options, True, scratch):
                        yield AgentEvent("status", note)
                    prompt = first_prompt
                    run_id = await self._start(mc, state, prompt, turn_id=turn_id)
                # Only acknowledge the snapshot included in the accepted turn. Steers
                # arriving during upload/start belong to the following turn.
                del self._early_steer[:steer_count]
                for attempt in range(NO_WORK_RETRIES + 1):
                    self._run_id = run_id
                    self._usage_thread_id = state.thread_id
                    self._usage_runs.append(run_id)
                    self._watch_limit = None
                    evidence = self._run_evidence = _RunEvidence(run_id)
                    stream = HubActivityStream(run_id, state.activity_pos or None)
                    async for event in self._watch(mc, state.thread_id, run_id, stream):
                        yield _relative(event, state.remote_dir)
                    status = self._watch_status
                    reply = await self._read_reply(mc, state.thread_id, run_id)
                    for event in stream.finish(reply):
                        yield _relative(event, state.remote_dir)
                    state.activity_pos = stream.cursor or 0
                    state.save()
                    self._run_id = None
                    self._finalizing_turn = True
                    self._sync_no_work = False
                    self._write_sidecar(
                        state,
                        turn_id=turn_id,
                        phase="finalizing",
                        thread_id=state.thread_id,
                        run_id=run_id,
                        prompt_sha256=self._active_prompt_sha256,
                        pre_cursor=state.activity_pos,
                    )
                    sync_error = None
                    try:
                        sync = ""
                        if not recovery_phase:
                            sync = await self._sync_back(ssh, state, root, scratch)
                            sync_error = self._sync_failure or None
                        elif recovery_phase == "ack" and status == "completed" and not self._abort:
                            await self._verify_compact_ack(ssh, state, plan, scratch)
                    except (hw.HubWorkspaceError, OSError, tarfile.TarError) as exc:
                        sync = (f"[hub compact ACK FAILED: {exc}]" if recovery_phase
                                else f"[hub sync FAILED: {exc}] the hub copy {state.ws_id} is kept for a retry")
                        sync_error = sync
                    failure = f"hub thread ended with status {status}; {evidence.description()}"
                    text = reply or f"(hub thread ended with status {status} without a reply)"
                    if not reply and status in {"failed", "cancelled", "rolled_back"}:
                        text += f"\n{evidence.description()}"
                    for outbox_ev in getattr(self, "_pending_outbox_events", []):
                        yield outbox_ev
                    self._pending_outbox_events = []
                    yield AgentEvent("text", text)
                    if sync and sync.strip():
                        yield AgentEvent("status", sync.strip())
                    if status == "failed" and (evidence.request_too_large or is_request_too_large(banner=reply)):
                        if not sync_error:
                            self._clear_sidecar(state, turn_id=turn_id)
                        raise HubError("HTTP 413", invalid_params=True)
                    limit = self._watch_limit or evidence.limit or _provider_limit(reply, failed=status == "failed")
                    if limit:
                        if not sync_error:
                            self._clear_sidecar(state, turn_id=turn_id)
                        raise HubProviderLimit(limit)
                    if sync_error:
                        if not state.pending_sync:
                            self._clear_sidecar(state, turn_id=turn_id)
                        raise hw.HubWorkspaceError(sync_error)
                    if (not recovery_phase and status in {"failed", "cancelled"} and not reply and not self._abort
                            and not evidence.tool_activity and evidence.activity_complete
                            and self._sync_no_work and attempt < NO_WORK_RETRIES):
                        delay = attempt + 1
                        note = (f"hub: {failure}; no work detected; retry {attempt + 1}/{NO_WORK_RETRIES} "
                                f"on the same thread in {delay}s")
                        logger.warning("%s", note)
                        yield AgentEvent("status", note)
                        await asyncio.sleep(delay)
                        if self._abort:
                            self._clear_sidecar(state, turn_id=turn_id)
                            return
                        # Never use _start here: its refused-thread fallback can change threads.
                        # An uncertain send is propagated, never replayed.
                        await hw.check_workspace_file_policy(ssh, state)
                        wire = await self._wire_message(mc, state, prompt)
                        retry_sha = _prompt_sha256(wire)
                        retry_cursor = int(getattr(state, "activity_pos", 0) or 0)
                        self._write_sidecar(
                            state,
                            turn_id=turn_id,
                            phase="prepared",
                            thread_id=state.thread_id,
                            run_id="",
                            prompt_sha256=retry_sha,
                            pre_cursor=retry_cursor,
                        )
                        self._write_sidecar(
                            state,
                            turn_id=turn_id,
                            phase="may_have_sent",
                            thread_id=state.thread_id,
                            run_id="",
                            prompt_sha256=retry_sha,
                            pre_cursor=retry_cursor,
                        )
                        sent = await mc.tool_call("t3_thread_send", {
                            "threadId": state.thread_id, "message": wire, "mode": "auto"})
                        if not isinstance(sent, dict) or not sent.get("runId"):
                            raise HubError("Hub retry send returned no runId")
                        self._finalizing_turn = False
                        run_id = sent["runId"]
                        self._write_sidecar(
                            state,
                            turn_id=turn_id,
                            phase="watching",
                            thread_id=state.thread_id,
                            run_id=run_id,
                            prompt_sha256=retry_sha,
                            pre_cursor=retry_cursor,
                        )
                        continue
                    self._clear_sidecar(state, turn_id=turn_id)
                    if (status in {"failed", "cancelled", "interrupted", "rolled_back"}
                            or (recovery_phase and status != "completed")):
                        raise hw.HubWorkspaceError(failure)
                    break
        finally:
            self._run_id = None
            hw.rmtree_quiet(scratch)

    async def _verify_compact_ack(self, ssh: hw.HubSsh, state: hw.WorkspaceState,
                                  plan: hw.UploadPlan, scratch: Path) -> None:
        # A command left here could run on the next regular sync. Discard it
        # without parsing and check the remaining tree before allowing reuse.
        await hw.check_workspace_file_policy(ssh, state)
        await ssh.delete_files(state.remote_dir, [OUTBOX_NAME])
        snapshot = scratch / "ack.tar"
        await ssh.get(state.remote_dir, snapshot)
        await asyncio.to_thread(hw.verify_unchanged_snapshot, snapshot, plan)

    def _may_quarantine(self, options: hw.ProjectOptions, old: hw.WorkspaceState) -> bool:
        """Refused records may be stepped around only for a clean start: the owner's project option, or the
        persisted authorization of the clean generation being resumed. A clean generation is never exempt."""
        if old.clean_start:
            return False
        current = self._state
        return options.clean_start or bool(current and current.clean_start and old.ws_id in current.clean_start_of)

    def _quarantine(self, options: hw.ProjectOptions, retained: list[hw.WorkspaceState]) -> set[str]:
        """Local verdicts only (no hub call): ids of records refused by the file policy and stepped around."""
        found: set[str] = set()
        for old in ([self._state] if self._state is not None else []) + retained:
            try:
                old.assert_file_policy()
            except hw.HubFilePolicyError:
                if not self._may_quarantine(options, old):
                    raise
                found.add(old.ws_id)
        return found

    async def _provision(self, mc: HubClient, ssh: hw.HubSsh, root: Path, state: hw.WorkspaceState,
                         plan: hw.UploadPlan, options: hw.ProjectOptions, fresh: bool, scratch: Path) -> list[str]:
        """Bring the hub copy up to date with the worktree and make sure the hub project exists."""
        notes: list[str] = []
        hw.assert_file_policy(plan.manifest)
        await hw.check_workspace_file_policy(ssh, state)
        # Freeze old upload provenance before refreshing the mutable sync baseline.
        hw.capture_inputs(root, state, state.manifest if not fresh else plan.manifest)
        self._uv_ready = False
        if {"pyproject.toml", "uv.lock"} <= plan.manifest.keys():
            await ssh.ensure_uv(scratch)
            self._uv_ready = True
        tar_path = scratch / "in.tar"
        if fresh and options.persistent and not state.clean_start:
            sent, dropped = await hw.provision_from_base(ssh, root, self._scope, plan, state.remote_dir)
            notes.append(f"hub: persistent project copy reused ({sent} changed files sent, {dropped} removed)")
            state.manifest = dict(plan.manifest)
            state.uploaded = True
            state.save()
        elif fresh:
            await asyncio.to_thread(hw.write_tar, root, sorted(plan.manifest), tar_path, plan=plan)
            await ssh.put(state.remote_dir, tar_path)
            state.manifest = dict(plan.manifest)
            state.uploaded = True
            state.save()
        else:
            send, drop = hw.local_delta(root, plan, state.manifest, keep=set(state.hub_made))
            if send or drop:
                snapshot = scratch / "before-refresh.tar"
                await ssh.get(state.remote_dir, snapshot)
                await asyncio.to_thread(hw.check_refresh, snapshot, state.manifest, plan,
                                        send, drop, state.input_manifest or {})
            if send:
                await asyncio.to_thread(hw.write_tar, root, send, tar_path, plan=plan)
                await ssh.put(state.remote_dir, tar_path)
            await ssh.delete_files(state.remote_dir, drop)
            for rel in send:
                state.manifest[rel] = plan.manifest[rel]
            for rel in drop:
                state.manifest.pop(rel, None)
            state.save()
        if not state.project_id:
            project = await mc.tool_call("t3_project_create", {
                "title": self._worker_title() or f"orchestra {state.ws_id}",
                "workspaceRoot": state.remote_dir})
            state.project_id = project["id"] if isinstance(project, dict) else ""
            if not state.project_id:
                raise hw.HubWorkspaceError("hub project registration returned no id")
            state.ephemeral_project = True
            state.save()
        return notes

    def _current_paths(self, state: hw.WorkspaceState) -> list[str]:
        if self._paths_source is not None:
            return list(self._paths_source() or [])      # empty = ownership cleared = no narrowing
        return list(self._paths or state.paths or [])

    def _upload_note(self, fresh: bool, plan: hw.UploadPlan) -> str:
        skipped = f", {len(plan.skipped)} excluded (credentials/limits)" if plan.skipped else ""
        kind = "uploading" if fresh else "refreshing"
        extra = ""
        if plan.materialized:
            extra += f"; added to the sparse checkout: {', '.join(plan.materialized)}"
        if plan.new_paths:
            extra += f"; new: {', '.join(plan.new_paths)}"
        return f"hub: {kind} {len(plan.manifest)} files ({plan.total_bytes // 1024} KiB){skipped}{extra}"

    def _prompt(self, message: str, *, first: bool) -> str:
        parts = list(self._early_steer) + [message]
        body = "\n\n".join(parts)
        if not first:
            who = self._bridge.identity() if self._bridge is not None else None
            workers = orchestrator_workers_snapshot(who) if is_orchestrator_identity(who) else ""
            # Also update a thread that predates uv provisioning, or resumed without PATH.
            return (_specialist_instructions(self._worker_context())
                    + (hw.HUB_UV_INSTRUCTIONS if self._uv_ready else "") + workers + body)
        return self._preamble() + body

    def _preamble(self) -> str:
        task = _branch_task_ref(self.cwd).lstrip("#")
        who = self._bridge.identity() if self._bridge is not None else None
        return hub_preamble(who, task if task != "hub" else "",
                            has_link=self._bridge is not None and not self.compact_recovery_phase,
                            specialist_context=self._worker_context())

    def _worker_title(self) -> str | None:
        """Visible label only: storage and resume keep their unique workspace identity."""
        who = self._bridge.identity() if self._bridge is not None else None
        name = (getattr(who, "name", "") or "").strip()
        return f"hub-{name}" if name else None

    async def _wire_message(self, mc: HubClient, state: hw.WorkspaceState, prompt: str) -> str:
        known = hw.known_secret_values([getattr(mc, "_token", "")])
        prompt = _redact_history(prompt, known)
        hw.assert_no_secret(prompt, known, "the task prompt")
        units = len(prompt.encode("utf-16-le", errors="surrogatepass")) // 2
        if units <= HUB_MESSAGE_MAX_UNITS:
            return prompt
        if self._ssh is None:
            raise hw.HubWorkspaceError("hub workspace transport is unavailable for the task prompt")
        data = prompt.encode("utf-8")
        scratch = hw.local_scratch()
        try:
            rel = await self._ssh.put_prompt(state.remote_dir, data, scratch)
        finally:
            hw.rmtree_quiet(scratch)
        logger.info("hub message via workspace: %d UTF-16 units, %d UTF-8 bytes", units, len(data))
        return (
            f"Read ./{rel} in full before acting. It is the complete message for this turn "
            f"({len(data)} UTF-8 bytes), delivered through the private workspace because it "
            "exceeds the hub message field limit. Read in chunks if needed; follow all its "
            "instructions and preserve their order. Do not edit this broker input file."
        )

    async def _start(
        self,
        mc: HubClient,
        state: hw.WorkspaceState,
        prompt: str,
        *,
        turn_id: str | None = None,
    ) -> str:
        self._ensure_model_allowed()
        eff_turn_id = turn_id or f"hubturn-{uuid4().hex[:16]}"
        # A reconstructed backend can resume a thread created with an older effort.
        selection = await self._model_selection(mc, self.model, self._effort)
        if state.thread_id:
            sent_crossed_transport = False
            try:
                who = self._bridge.identity() if self._bridge is not None else None
                context = self._worker_context()
                resumed = prompt
                if _hub_rule_scope(who, context):
                    rules = _hub_rule_block(who, context) or (
                        "<temporary-rules>\n(no active temporary rules)\n</temporary-rules>"
                    )
                    # The prior thread may have received a rule before a backend
                    # restart. An empty snapshot must revoke it just like a new one.
                    resumed = ("[Orchestra: this temporary-rules block replaces all earlier "
                               "temporary-rules blocks.]\n" + rules + "\n\n" + prompt)
                wire = await self._wire_message(mc, state, resumed)
                prompt_sha = _prompt_sha256(wire)
                pre_cursor = int(getattr(state, "activity_pos", 0) or 0)
                self._write_sidecar(
                    state,
                    turn_id=eff_turn_id,
                    phase="prepared",
                    thread_id=state.thread_id,
                    run_id="",
                    prompt_sha256=prompt_sha,
                    pre_cursor=pre_cursor,
                )
                if self._effort is not None:
                    await mc.tool_call("t3_thread_configure", {
                        "threadId": state.thread_id, "modelSelection": selection})
                self._write_sidecar(
                    state,
                    turn_id=eff_turn_id,
                    phase="may_have_sent",
                    thread_id=state.thread_id,
                    run_id="",
                    prompt_sha256=prompt_sha,
                    pre_cursor=pre_cursor,
                )
                sent_crossed_transport = True
                sent = await mc.tool_call("t3_thread_send", {
                    "threadId": state.thread_id, "message": wire, "mode": "auto"})
            except HubError as exc:
                # Delivery is uncertain on transport errors. Launching again can duplicate work.
                if exc.retryable or exc.invalid_params or (
                    not sent_crossed_transport and is_effort_override(self.model, self._effort)
                ):
                    if exc.invalid_params or not sent_crossed_transport:
                        self._clear_sidecar(state, turn_id=eff_turn_id)
                    raise
                logger.warning("hub thread %s unusable (%s); starting a new one", state.thread_id, exc)
                preamble = self._preamble()
                if not prompt.startswith(preamble):
                    prompt = preamble + prompt
            else:
                if not isinstance(sent, dict) or not sent.get("runId"):
                    raise HubError("Hub send returned no runId")
                run_id = sent["runId"]
                self._write_sidecar(
                    state,
                    turn_id=eff_turn_id,
                    phase="watching",
                    thread_id=state.thread_id,
                    run_id=run_id,
                    prompt_sha256=prompt_sha,
                    pre_cursor=pre_cursor,
                )
                self._prompt_chars += len(resumed) - len(prompt)
                return run_id
        wire = await self._wire_message(mc, state, prompt)
        launch_sha = _prompt_sha256(wire)
        self._write_sidecar(
            state,
            turn_id=eff_turn_id,
            phase="prepared",
            thread_id="",
            run_id="",
            prompt_sha256=launch_sha,
            pre_cursor=0,
        )
        launch_args = {
            "title": self._worker_title() or state.ws_id, "projectId": state.project_id, "message": wire,
            "modelSelection": selection,
        }
        # Antigravity advertises no runtimeModes. Let Hub select a supported
        # inherited mode; never force the other providers' full-access contract.
        if HUB_MODELS[self.model][0] != "antigravity":
            launch_args["runtimeMode"] = "full-access"
        self._write_sidecar(
            state,
            turn_id=eff_turn_id,
            phase="may_have_sent",
            thread_id="",
            run_id="",
            prompt_sha256=launch_sha,
            pre_cursor=0,
        )
        try:
            launched = await mc.tool_call("t3_thread_launch", launch_args)
        except HubError as exc:
            if exc.invalid_params:
                self._clear_sidecar(state, turn_id=eff_turn_id)
            raise
        if not isinstance(launched, dict) or not launched.get("threadId"):
            raise HubError("Hub launch returned no threadId")
        state.thread_id = launched["threadId"]
        state.save()
        run_id = launched.get("runId")
        if not run_id:
            self._write_sidecar(
                state,
                turn_id=eff_turn_id,
                phase="may_have_sent",
                thread_id=state.thread_id,
                run_id="",
                prompt_sha256=launch_sha,
                pre_cursor=0,
            )
            raise HubError("Hub launch returned no runId")
        self._write_sidecar(
            state,
            turn_id=eff_turn_id,
            phase="watching",
            thread_id=state.thread_id,
            run_id=run_id,
            prompt_sha256=launch_sha,
            pre_cursor=0,
        )
        return run_id

    async def _watch(self, mc: HubClient, thread_id: str, run_id: str,
                     stream: HubActivityStream) -> AsyncIterator[AgentEvent]:
        """Wait for the run, translating new timeline items into events every poll slice."""
        limit = float(os.environ.get("ORCHESTRA_HUB_TURN_TIMEOUT_S", "14400"))
        deadline = time.monotonic() + limit
        while True:
            waited = await self._watch_call(mc, "t3_thread_wait", {
                "threadId": thread_id, "runId": run_id, "timeoutMs": WAIT_SLICE_MS})
            status = waited.get("status", "") if isinstance(waited, dict) else ""
            status_limit = _provider_limit(status)
            terminal = not (isinstance(waited, dict) and waited.get("timedOut")) and (status in TERMINAL or status_limit is not None)
            for event in await self._poll(mc, thread_id, stream):
                yield event
            if terminal:
                if self._run_evidence is not None:
                    self._run_evidence.provider_failure(waited)
                self._watch_limit = self._watch_limit or status_limit or _provider_limit(waited)
                self._watch_status = status
                return
            if self._abort:
                self._watch_status = "interrupted"
                return
            if time.monotonic() > deadline:
                with contextlib.suppress(Exception):
                    await mc.tool_call("t3_thread_interrupt", {"threadId": thread_id})
                raise HubError("hub thread exceeded the turn time limit")

    async def _watch_call(self, mc: HubClient, name: str, arguments: dict):
        """Bounded recovery for read calls only; never replay a send or launch here."""
        last_error = None
        try:
            async with asyncio.timeout(60):
                for attempt in range(5):
                    try:
                        return await mc.tool_call(name, arguments)
                    except HubError as exc:
                        if not exc.retryable or attempt == 4 or self._abort:
                            raise
                        last_error = exc
                        delay = 2 ** attempt
                        logger.warning("hub %s failed; retrying in %ss: %s", name, delay, exc)
                        await asyncio.sleep(delay)
        except TimeoutError:
            if last_error is not None:
                raise last_error from None
            raise HubError("hub watch request exceeded 60 seconds", retryable=True) from None

    async def _poll(self, mc: HubClient, thread_id: str, stream: HubActivityStream) -> list[AgentEvent]:
        """New timeline items since the cursor. A failed poll only loses live detail, never the turn."""
        events: list[AgentEvent] = []
        try:
            for _ in range(20):
                args = {"threadId": thread_id, "view": "activity", "limit": 100, "maxCharsPerItem": 6000}
                if stream.cursor is not None:
                    args["afterPosition"] = stream.cursor
                page = await self._watch_call(mc, "t3_thread_read", args)
                if self._run_evidence is not None:
                    self._run_evidence.page(page)
                    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                        self._run_evidence.activity_complete = False
                items = page.get("items", []) if isinstance(page, dict) else []
                events.extend(stream.feed(items))
                if not (isinstance(page, dict) and page.get("hasMore")) or not items:
                    if isinstance(page, dict) and page.get("hasMore") and self._run_evidence is not None:
                        self._run_evidence.activity_complete = False
                    break
            else:
                if self._run_evidence is not None:
                    self._run_evidence.activity_complete = False
        except HubError as exc:
            if self._run_evidence is not None:
                self._run_evidence.activity_complete = False
            logger.warning("hub activity poll failed: %s", exc)
        return events

    async def _read_reply(self, mc: HubClient, thread_id: str, run_id: str) -> str:
        read = await self._watch_call(mc, "t3_thread_read", {
            "threadId": thread_id, "view": "messages", "limit": 100})
        if isinstance(read, dict):
            if self._run_evidence is not None:
                self._run_evidence.page(read)
            for run in (read.get("recentRuns") or []) + (read.get("runs") or []):
                if isinstance(run, dict) and (run.get("id") or run.get("runId")) == run_id:
                    self._watch_limit = self._watch_limit or _provider_limit(run)
        return _last_assistant_text(read, run_id) or ""

    async def _sync_back(self, ssh: hw.HubSsh, state: hw.WorkspaceState, root: Path,
                         scratch: Path) -> str:
        await hw.check_workspace_file_policy(ssh, state)
        out = state.path().with_suffix(".sync.tar")
        if not state.pending_sync:
            out.parent.mkdir(parents=True, exist_ok=True)
            # No journal references this file: a prior return either finished or
            # stopped before import. Do not keep an orphan beside a new download.
            out.unlink(missing_ok=True)
            out.with_suffix(".tmp").unlink(missing_ok=True)
            downloaded = scratch / "out.tar"
            await ssh.get(state.remote_dir, downloaded, max_out=None)
            hw.capture_inputs(root, state, state.manifest)
            # Retain the exact snapshot before applying it. An import interrupted
            # between file replacement and state.save can then be replayed safely.
            retaining = asyncio.create_task(asyncio.to_thread(
                self._retain_sync_snapshot, downloaded, out, state))
            await self._await_sync_task(retaining)
        # to_thread cannot be cancelled. Drain the transaction before callers can
        # remove scratch/start another import; cancellation must not race a commit.
        task = asyncio.create_task(self._finish_sync(ssh, state, root, out))
        return await self._await_sync_task(task)

    def _retain_sync_snapshot(self, downloaded: Path, out: Path, state: hw.WorkspaceState) -> None:
        try:
            os.replace(downloaded, out)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            # A different filesystem requires one bounded copy. Publish only the
            # complete file; retain the source and remove a partial copy on error.
            retained = out.with_suffix(".tmp")
            try:
                with downloaded.open("rb") as source, retained.open("wb") as target:
                    shutil.copyfileobj(source, target, length=64 * 1024)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(retained, out)
                downloaded.unlink()
            finally:
                retained.unlink(missing_ok=True)
        # The shielded step includes the journal save. Cancellation after moving
        # the snapshot leaves a resumable import, before any worktree writes.
        state.pending_sync = {"phase": "import", "before": dict(state.manifest),
                              "provider_status": self._watch_status}
        state.save()

    async def _await_sync_task(self, task: asyncio.Task):
        cancelled = False
        # Event-driven drain, including a repeated Stop/shutdown cancellation.
        # Each wait suspends on the same task; no polling or timed retry.
        while True:
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = self._abort = True
                continue
            except Exception:
                if not cancelled:
                    raise
                logger.exception("hub sync remains pending after cancellation")
                raise asyncio.CancelledError from None
            if cancelled:
                raise asyncio.CancelledError
            return result

    async def _finish_sync(self, ssh: hw.HubSsh, state: hw.WorkspaceState,
                           root: Path, out: Path) -> str:
        pending = state.pending_sync
        if pending["phase"] == "import":
            before = pending["before"]
            result = await asyncio.to_thread(hw.apply_changes, out, root, before,
                                            inputs=state.input_manifest)
            # Replay also accounts for files already replaced/deleted before a
            # broker crash. Immutable-input and conflict decisions still belong
            # to apply_changes, never to this journal.
            result.changed = sorted(set(result.changed) | {
                rel for rel, digest in result.manifest.items()
                if rel != result.mirror and before.get(rel) != digest})
            result.deleted = sorted(set(result.deleted) | (set(before) - set(result.manifest)
                                    - set(state.input_manifest or {}) - {result.mirror}))
            self._record_sync(state, result, before)
        if pending["phase"] == "commit":
            changed, deleted = pending["changed"], pending["deleted"]
            commit, unstaged = "", []
            if changed or deleted:
                message = f"{_branch_task_ref(self.cwd)}: hub worker turn {state.turns} ({self.model})"
                try:
                    # A crash after git commit but before saving its receipt must
                    # recover the existing HEAD instead of committing it twice.
                    tree = await asyncio.to_thread(hw._git_out, root, "ls-tree", "-r", "--name-only",
                                                   "-z", "HEAD", "--", *changed, *deleted)
                    tracked = set(tree.stdout.decode().split("\0")) if tree and not tree.returncode else set()
                    already_committed = (tree is not None and tree.returncode == 0 and set(changed) <= tracked
                                         and not (set(deleted) & tracked))
                    for rel in changed:
                        path = root / rel
                        if path.is_symlink() or not path.is_file() or hw.sha256_file(path) != state.manifest[rel]:
                            raise hw.HubWorkspaceError(f"imported path changed before commit: {rel}")
                        blob = await asyncio.to_thread(hw._git_out, root, "show", f"HEAD:{rel}")
                        already_committed = bool(already_committed and blob and blob.returncode == 0
                                                 and hashlib.sha256(blob.stdout).hexdigest() == state.manifest[rel])
                    if any(os.path.lexists(root / rel) for rel in deleted):
                        raise hw.HubWorkspaceError("deleted import path reappeared before commit")
                    if not already_committed:
                        commit, unstaged = await asyncio.to_thread(
                            hw.commit_sync, root, changed, deleted, message)
                except (hw.HubWorkspaceError, OSError, subprocess.SubprocessError) as exc:
                    pending["commit_error"] = f"NOT COMMITTED ({exc})"
            head = await asyncio.to_thread(hw._git_out, root, "rev-parse", "--short", "HEAD")
            sha = head.stdout.decode().strip() if head and head.returncode == 0 else ""
            lines = [f"[hub sync] changed {len(changed)}, deleted {len(deleted)}"
                     + (f", commit {commit}" if commit else "") + (f", local HEAD {sha}" if sha else "")]
            if pending.get("commit_error"):
                lines.append(pending["commit_error"])
            if unstaged:
                lines.append("left uncommitted in the worktree (git refused them): "
                             + "; ".join(f"{p} ({why})" for p, why in unstaged[:20]))
            if pending["conflicts"]:
                lines.append("conflicts (both sides changed, hub copy NOT applied): "
                             + ", ".join(pending["conflicts"][:20]))
            if pending["rejected"]:
                lines.append("rejected: " + "; ".join(f"{p} ({why})" for p, why in pending["rejected"][:20]))
            warnings = [(p, why) for p, why in pending["rejected"]
                        if hw.benign_artifact_rejection(p, why)]
            bad_rejected = [(p, why) for p, why in pending["rejected"]
                            if not hw.benign_artifact_rejection(p, why)]
            bad_unstaged = []
            for path, why in unstaged:
                ignored = await asyncio.to_thread(hw._git_out, root, "check-ignore", "--quiet", "--", path)
                if (Path(path).suffix.lower() in hw.MEDIA_ARTIFACT_SUFFIXES
                        and ignored is not None and ignored.returncode == 0):
                    warnings.append((path, "gitignored media artifact"))
                else:
                    bad_unstaged.append((path, why))
            for path, why in warnings:
                record = [path, why]
                if record not in state.artifact_warnings:
                    logger.warning("hub sync artifact excluded: %s (%s)", path, why)
                    state.artifact_warnings.append(record)
            failed = bool(pending.get("commit_error") or bad_unstaged or pending["conflicts"] or bad_rejected)
            if warnings:
                lines.append("warning: oversized/ignored artifacts excluded; code sync retained")
                pending["no_work"] = False  # Artifact-only output is complete, not a reason to rerun the model.
            pending.update(phase="report", summary="\n".join(lines), failed=failed)
            # Final outcome and report identities are durable before any delivery.
            state.save()
        self._sync_failure = pending["summary"] if pending["failed"] else ""
        self._sync_no_work = pending["no_work"]
        outcome = "partial/failed" if pending["failed"] else "ok"
        provider = pending["provider_status"]
        if self._abort or provider in {"failed", "cancelled", "interrupted", "rolled_back"}:
            outcome = "failed/interrupted"
        if "report_context" not in pending:
            pending["report_context"] = f"[hub result] status={outcome}; provider={provider or 'unknown'}\n{pending['summary']}"
            if self._bridge is not None:
                from app.turn_signals import hub_completion_action

                who = self._bridge.identity()
                role = getattr(who, "role", "")
                action = hub_completion_action(
                    {"id": getattr(who, "session_id", ""), "name": getattr(who, "name", ""),
                     "branch": getattr(who, "branch", ""), "backend_type": "hub",
                     "is_orchestrator": not role or role in {"orchestrator", "sub-orchestrator"}},
                    turn_ok=outcome == "ok" and provider == "completed",
                )
                if action:
                    pending["report_context"] += "\n\n[broker next_action] " + json.dumps(action, ensure_ascii=False)
            state.save()
        # Keep archive diagnostics without restoring V-1206's removed transfer cap.
        archive_size = f"{out.stat().st_size} bytes" if out.exists() else "unavailable (outcome retained)"
        lines = [pending["summary"], f"return archive {archive_size}; workspace {state.ws_id}"]
        line = await self._run_outbox(ssh, state, b"", context=pending["report_context"])
        if line:
            lines.append(line)
        state.pending_sync = {}
        state.save()
        out.unlink(missing_ok=True)
        return "\n".join(lines)

    def _record_sync(self, state: hw.WorkspaceState, result: hw.SyncResult, before: dict) -> None:
        no_work = not (result.changed or result.deleted or result.conflicts
                       or result.rejected or result.outbox or result.manifest != before)
        state.manifest = result.manifest
        imported = {r for r, d in result.manifest.items() if before.get(r) != d}
        state.hub_made = sorted(((set(state.hub_made) | imported) & set(result.manifest)) - {result.mirror})
        self._sync_changed_files += len(result.changed) + len(result.deleted)
        state.turns += 1
        who = self._bridge.identity() if self._bridge is not None else None
        entries, dropped = parse_outbox(
            result.outbox,
            role=getattr(who, "role", "worker"),
            is_orchestrator=is_orchestrator_identity(who),
        )
        for entry in entries:
            entry["_delivery_id"] = str(uuid4())
        state.pending_sync.update(phase="commit", changed=result.changed, deleted=result.deleted,
                                  conflicts=result.conflicts, rejected=result.rejected,
                                  entries=entries, dropped=dropped, done=[], no_work=no_work,
                                  has_outbox=bool(result.outbox.strip()))
        state.save()

    async def _run_outbox(self, ssh: hw.HubSsh, state: hw.WorkspaceState, data: bytes,
                          *, context: str = "") -> str:
        """Run what the hub agent queued for Orchestra, then empty the file on the hub."""
        if context:
            pending = state.pending_sync
            if pending["has_outbox"]:
                # The local journal owns these entries before remote acknowledgement.
                # Failure keeps the journal and prevents a new upload/provider turn.
                await ssh.delete_files(state.remote_dir, [OUTBOX_NAME])
            if pending["entries"] and self._bridge is None:
                raise hw.HubWorkspaceError("hub outbox delivery pending: this worker has no Orchestra link")
            while pending["entries"]:
                entry = pending["entries"][0]
                sent = {**entry, "args": dict(entry["args"])}
                if entry["tool"] == "send_message":
                    # Check the original message before context makes even an
                    # empty/invalid report look deliverable. Keep it for repair.
                    planned = _request_for(entry["tool"], entry["args"], self._bridge.identity())
                    if isinstance(planned, str):
                        raise hw.HubWorkspaceError("hub outbox delivery pending: " + planned)
                    sent["args"]["message"] = context + "\n\nWorker report:\n" + str(entry["args"].get("message", ""))
                ran = await self._bridge.run(
                    [sent], mark_reported=not self._recovering_sync or bool(self._sync_failure))
                if ran.dropped and (entry["tool"] == "send_message"
                                    or ran.dropped != ran.rejected):
                    # A lost response may already have accepted the report. Retry
                    # its saved delivery_id through the existing durable API owner.
                    raise hw.HubWorkspaceError("hub outbox delivery pending: " + "; ".join(ran.dropped))
                ev_idx = len(pending.get("done", [])) + len(pending.get("dropped", []))
                canonical_outbox = f"mcp__orchestra__{entry['tool']}"
                out_tid = f"hub_outbox:{state.ws_id}:{ev_idx}:{entry['tool']}"
                ev_list = getattr(self, "_pending_outbox_events", None)
                if ev_list is None:
                    ev_list = []
                    self._pending_outbox_events = ev_list
                ev_list.append(AgentEvent(
                    "tool_use",
                    f"{canonical_outbox}: {json.dumps(entry.get('args') or {}, ensure_ascii=False)}",
                    metadata={"tool_use_id": out_tid, "tool_name": canonical_outbox, "short_name": entry["tool"]},
                ))
                out_msg = "; ".join(ran.done or ran.dropped) or ("ok" if not ran.dropped else "dropped")
                ev_list.append(AgentEvent(
                    "tool_result",
                    out_msg,
                    metadata={"tool_use_id": out_tid, "tool_name": canonical_outbox, "is_error": bool(ran.dropped)},
                ))
                pending["done"].extend(ran.done)
                pending["dropped"].extend(ran.dropped)
                pending["entries"].pop(0)
                state.save()
            report = OutboxReport(done=pending["done"], dropped=pending["dropped"])
            for reason in report.dropped:
                logger.warning("hub outbox of %s: dropped %s", state.ws_id, reason)
            return report.summary()
        if not data.strip():
            return ""
        who = self._bridge.identity() if self._bridge is not None else None
        entries, dropped = parse_outbox(
            data,
            role=getattr(who, "role", "worker"),
            is_orchestrator=is_orchestrator_identity(who),
        )
        report = OutboxReport(dropped=dropped)
        try:
            await ssh.delete_files(state.remote_dir, [OUTBOX_NAME])   # each entry runs at most once
        except hw.HubWorkspaceError as exc:
            report.dropped.append(f"outbox not cleared on the hub, entries skipped: {exc}")
            entries = []
        if entries and self._bridge is None:
            report.dropped.append(f"{len(entries)} entries: this worker has no Orchestra link")
        elif entries:
            ran = await self._bridge.run(entries)
            report.done, report.dropped = ran.done, report.dropped + ran.dropped
        for reason in report.dropped:
            logger.warning("hub outbox of %s: dropped %s", state.ws_id, reason)
        return report.summary()

    # ── accounting ──

    def _turn_end(self, ok: bool, stop_reason: str, detail: str, telemetry=None, *, ended=None) -> AgentEvent:
        telemetry = dict(telemetry or {})
        reasoning = telemetry.pop("reasoning_tokens", None)
        cost = telemetry.pop("cost_usd", 0.0)
        context_used = telemetry.pop("context_used_tokens", None)
        context_max = telemetry.pop("context_max_tokens", None)
        usage = TurnUsage(
            AggregateUsage.normalized(input_includes_cache=True, **(telemetry or {"accuracy": "unknown"})),
            current_context(context_used, context_max or get_model_spec(self.model).context_length,
                            unknown_reason="no current context from the final Hub root turn"),
        )
        ended = time.perf_counter() if ended is None else ended
        elapsed = (None if self._turn_started is None
                   else max(0, round((ended - self._turn_started) * 1000)))
        content = f"stop_reason={stop_reason}" + (f" ({detail})" if detail else "")
        return AgentEvent("turn_end", content, metadata={
            "event_id": str(uuid4()),
            "session_id": self.session_id,
            "ok": ok,
            "stop_reason": stop_reason,
            "num_turns": 1,
            "cost_usd": cost,
            "cost_usd_cached": cost,
            "cost_is_delta": True,
            "cache_hit": round(100 * usage.aggregate.cache_read_tokens / usage.aggregate.input_tokens, 2)
            if usage.aggregate.input_tokens else 0.0,
            "billing_mode": "free",
            "cost_unaccounted": False,
            "provider_source_records": [],
            "turn_duration_ms": elapsed,
            "prompt_chars": self._prompt_chars,
            "response_chars": self._response_chars,
            "sync_changed_files": self._sync_changed_files,
            "api_duration_ms": None,
            "reasoning_tokens": reasoning,
            "duration_basis": "turn" if elapsed is not None else "incomplete",
            **usage.metadata(),
        }, usage=usage)

    def build_handoff_manifest(self, prepared, *, validation_profile: bool):
        from app.runtime_history import build_model_visible_manifest

        return build_model_visible_manifest(
            runtime="hub", model=self.model, effective_window=get_model_spec(self.model).context_length, system_prompt="",
            prepared=prepared, validation_profile=validation_profile,
            project_docs=getattr(prepared, "project_docs", ()), mcp_servers={})


async def archive_for_worktree(worktree: str, *, keep_ws_id: str = "",
                               ssh: hw.HubSsh | None = None, mc=None,
                               skip: frozenset[str] = frozenset(),
                               best_effort_remote_cleanup: bool = False) -> list[str]:
    """Close remote Hub resources after retaining local workspace metadata.

    Destructive release_for_worktree keeps its separate explicit-purge meaning.
    Preflight every record before remote archival or caller lifecycle teardown.
    When best_effort_remote_cleanup=True, a network/remote failure *after*
    durable local archival (state.archived=True) logs and returns instead of
    blocking DB archival; cleanup_orphaned_hub_artifacts finishes the tail later.
    """
    states = [state for state in hw.states_for_worktree(worktree)
              if state.ws_id != keep_ws_id and state.ws_id not in skip]
    for state in states:
        hw.assert_archive_ready(state)
    states = [state for state in states if not state.remote_released]
    if not states:
        return []
    ssh = ssh or hw.HubSsh.from_env()
    owns_client = mc is None and any(state.thread_id or state.project_id for state in states)
    if owns_client:
        problem = hub_configured()
        if problem:
            raise hw.HubWorkspaceError(problem)
        mc = HubClient.from_env()
        await mc.__aenter__()
    archived: list[str] = []
    try:
        for state in states:
            try:
                await hw.archive_workspace(state, ssh, mc)
                archived.append(state.ws_id)
            except Exception as exc:
                latest = hw.WorkspaceState.load(state.ws_id)
                if (best_effort_remote_cleanup
                        and latest is not None
                        and latest.archived
                        and not isinstance(exc, hw.HubFilePolicyError)):
                    logger.warning(
                        "hub remote cleanup pending for %s after durable archive (non-blocking): %s",
                        state.ws_id, exc,
                    )
                    archived.append(state.ws_id)
                    continue
                raise
    finally:
        if owns_client:
            await mc.__aexit__(None, None, None)
    return archived


async def release_for_worktree(worktree: str, *, keep_ws_id: str = "",
                               ssh: hw.HubSsh | None = None, mc=None,
                               skip: frozenset[str] = frozenset()) -> list[str]:
    """Explicit purge only: remove the worktree's Hub workspaces, optionally keeping a replacement.
    Supplied transports belong to the caller and are not closed here.
    Returns the workspace ids that were cleaned; a failure is raised after the rest ran."""
    states = [state for state in hw.states_for_worktree(worktree) if state.ws_id != keep_ws_id and state.ws_id not in skip]
    if not states:
        return []
    cleaned: list[str] = []
    errors: list[str] = []
    ssh = ssh or hw.HubSsh.from_env()
    owns_client = mc is None and hub_configured() is None
    if owns_client:
        mc = HubClient.from_env()
        await mc.__aenter__()
    try:
        for state in states:
            try:
                await hw.release_workspace(state, ssh, mc)
                cleaned.append(state.ws_id)
            except hw.HubFilePolicyError:
                raise
            except hw.HubWorkspaceError as exc:
                errors.append(f"{state.ws_id}: {exc}")
    finally:
        if owns_client:
            await mc.__aexit__(None, None, None)
    if errors:
        raise hw.HubWorkspaceError("; ".join(errors))
    return cleaned


ORPHAN_MIN_AGE_S = 3600


def _all_states() -> list[hw.WorkspaceState]:
    if not hw.STATE_DIR.is_dir():
        return []
    return [st for p in sorted(hw.STATE_DIR.glob("hub-*.json"))
            if (st := hw.WorkspaceState.load(p.stem)) is not None]


async def sweep_orphans(live_worktrees: set[str] | dict[str, str], *, min_age: float = ORPHAN_MIN_AGE_S) -> dict:
    """Retain unowned/old records; orphan status never authorizes data deletion.

    Compatibility keeps the existing report keys and signature. No remote scan,
    interrupt, archive or purge is allowed without a verified lifecycle owner.
    Existing workspace records and unrecorded remote objects remain untouched.
    """
    return {"released": [], "remote_dirs": [], "projects": [],
            "kept": len(_all_states()), "errors": []}


_ORPHAN_CLEANUP_LOCK = asyncio.Lock()


def _collect_live_hub_owners(
    live_worktrees: set[str] | None,
    live_ws_ids: set[str] | None,
) -> tuple[set[str], set[str], str | None]:
    """Collect active/idle/running session worktrees & hub ws_ids from DB + caller."""
    paths: set[str] = {os.path.realpath(p) for p in (live_worktrees or ()) if p}
    ws_ids: set[str] = {w for w in (live_ws_ids or ()) if w}
    try:
        from app.db import get_all_sessions
        rows = get_all_sessions()
    except Exception as exc:
        if live_worktrees is None or live_ws_ids is None:
            return paths, ws_ids, f"failed to read live sessions from DB: {exc}"
        return paths, ws_ids, None
    for row in rows:
        wt = row.get("worktree_path") or ""
        if wt:
            paths.add(os.path.realpath(wt))
        elif row.get("scope") and row.get("backend_type") == "hub":
            paths.add(os.path.realpath(row["scope"]))
        sid = row.get("session_id") or ""
        if sid and str(sid).startswith("hub-"):
            ws_ids.add(str(sid))
    return paths, ws_ids, None


async def cleanup_orphaned_hub_artifacts(
    *,
    ssh: hw.HubSsh | None = None,
    mc=None,
    live_worktrees: set[str] | None = None,
    live_ws_ids: set[str] | None = None,
    exclude_ws_ids: set[str] | None = None,
) -> dict:
    """Idempotent janitor: finish remote Hub cleanup for already archived/deleted sessions.

    Never touches live (idle/running/starting) sessions or records with pending_sync.
    Never deletes non-ephemeral user projects (archives only the thread instead).
    Best-effort per worker: transport errors are logged and reported without raising.
    """
    report: dict = {
        "projects_deleted": [],
        "threads_archived": [],
        "dirs_removed": [],
        "traces_scrubbed": [],
        "kept": 0,
        "already_clean": 0,
        "errors": [],
    }
    async with _ORPHAN_CLEANUP_LOCK:
        live_paths, live_ids, db_err = _collect_live_hub_owners(live_worktrees, live_ws_ids)
        if db_err:
            logger.warning("cleanup_orphaned_hub_artifacts aborted safely: %s", db_err)
            report["errors"].append(db_err)
            return report

        excluded = exclude_ws_ids or set()
        candidates: list[hw.WorkspaceState] = []
        for state in _all_states():
            wt_real = os.path.realpath(state.worktree) if state.worktree else ""
            if state.ws_id in excluded or state.ws_id in live_ids or (wt_real and wt_real in live_paths):
                report["kept"] += 1
                continue
            if state.pending_sync:
                report["kept"] += 1
                continue
            if state.remote_released and hw.is_traces_scrubbed(state.ws_id):
                report["already_clean"] += 1
                continue
            candidates.append(state)

        if not candidates:
            return report

        ssh = ssh or hw.HubSsh.from_env()
        owns_mc = False
        need_mc = mc is None and any((not st.remote_released) and st.project_id for st in candidates)
        if need_mc:
            problem = hub_configured()
            if problem:
                logger.warning("cleanup_orphaned_hub_artifacts: hub MCP unavailable (%s); continuing SSH-only where safe", problem)
                report["errors"].append(f"mcp: {problem}")
            else:
                mc = HubClient.from_env()
                await mc.__aenter__()
                owns_mc = True

        try:
            remote_root: str | None = None
            if ssh is not None:
                try:
                    remote_root = await ssh.root()
                except Exception as exc:
                    msg = f"ssh root failed: {exc}"
                    logger.warning("cleanup_orphaned_hub_artifacts: %s", msg)
                    report["errors"].append(msg)
                    ssh = None

            for state in candidates:
                if not state.archived:
                    state.archived = True
                    state.save()

                if not state.remote_released:
                    release_ok = True
                    if state.project_id:
                        if mc is None:
                            release_ok = False
                            report["errors"].append(f"{state.ws_id}: MCP client unavailable for project {state.project_id}")
                        else:
                            try:
                                outcome = await hw._cleanup_project_or_archive_thread(state, mc)
                                if outcome == "deleted":
                                    report["projects_deleted"].append(state.project_id)
                                elif outcome == "thread_archived" and state.thread_id:
                                    report["threads_archived"].append(state.thread_id)
                            except Exception as exc:
                                release_ok = False
                                msg = f"{state.ws_id}: project cleanup failed: {exc}"
                                logger.warning("cleanup_orphaned_hub_artifacts: %s", msg)
                                report["errors"].append(msg)

                    if state.remote_dir:
                        if ssh is None:
                            release_ok = False
                            report["errors"].append(f"{state.ws_id}: SSH unavailable for dir removal")
                        elif not hw.is_safe_hub_workspace_dir(state.remote_dir, expected_root=remote_root):
                            release_ok = False
                            msg = f"{state.ws_id}: refused unsafe workspace path {state.remote_dir!r}"
                            logger.warning("cleanup_orphaned_hub_artifacts: %s", msg)
                            report["errors"].append(msg)
                        else:
                            try:
                                await ssh.remove(state.remote_dir)
                                report["dirs_removed"].append(state.remote_dir)
                            except Exception as exc:
                                release_ok = False
                                msg = f"{state.ws_id}: dir remove failed: {exc}"
                                logger.warning("cleanup_orphaned_hub_artifacts: %s", msg)
                                report["errors"].append(msg)

                    if release_ok:
                        state.remote_released = True
                        state.save()

                if not hw.is_traces_scrubbed(state.ws_id):
                    if ssh is None:
                        report["errors"].append(f"{state.ws_id}: SSH unavailable for trace scrub")
                    else:
                        scrub = getattr(ssh, "scrub_traces", None)
                        if callable(scrub):
                            try:
                                await scrub(state.ws_id, state.thread_id)
                                hw.mark_traces_scrubbed(state.ws_id)
                                report["traces_scrubbed"].append(state.ws_id)
                            except Exception as exc:
                                msg = f"{state.ws_id}: trace scrub failed: {exc}"
                                logger.warning("cleanup_orphaned_hub_artifacts: %s", msg)
                                report["errors"].append(msg)
        finally:
            if owns_mc and mc is not None:
                await mc.__aexit__(None, None, None)

        return report
