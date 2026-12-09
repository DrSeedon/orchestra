"""Zero-Downtime Step 1: Honest Soft-Drain Gate (DrainController, admission, durable parking).

State machine (synchronous event-loop CAS on `(state, drain_id)`):
    OPEN -> SOFT_DRAIN -> COMMITTING

- OPEN: all normal work admitted.
- SOFT_DRAIN: same-turn operations (Class S: steers, permissions, stops, MCP HTTP
  calls from running turns) and finite pre-reserved substeps (Class B: in-progress
  compaction substeps, heartbeat reconnect of a running turn) pass; ALL new
  provider executions (Class N) are durably parked in `message_deliveries`
  (never failed with `FAILED_BEFORE_SUBMIT`). HTTP remains open (never 503).
- COMMITTING: mutating HTTP returns 503 `restart_pending`; all provider starts
  refused/parked while durable state flushes and the process restarts.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import logging
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Awaitable, Callable, Literal
import uuid

from app.errtext import err_text
from app.events import InjectedMessage, MessageProvenance

logger = logging.getLogger("orchestra.restart_drain")

NS_DRAIN = uuid.UUID("7f3b5c1e-8c9d-4a2b-9e6f-1a2b3c4d5e6f")

VALID_DRAIN_MODES = frozenset({"graceful", "drain_then_force", "force"})
#: Owner decision 2026-12-09 (supersedes 2026-12-05 wait_for_idle default):
#: restarts default to immediate (`force`); `graceful` / `drain_then_force` are opt-in.
DEFAULT_RESTART_MODE = "force"
DEFAULT_DRAIN_TIMEOUT_S = 90
MIN_DRAIN_TIMEOUT_S = 10
MAX_DRAIN_TIMEOUT_S = 900

_CACHED_CODE_REV: str | None = None


class DrainState(str, Enum):
    OPEN = "open"
    SOFT_DRAIN = "soft_drain"
    COMMITTING = "committing"


class DrainingRefused(RuntimeError):
    """Provider execution refused because a restart drain is active.

    `parkable = True` signals callers to park durably instead of surfacing a failure.
    """

    parkable: bool = True

    def __init__(
        self,
        message: str = "",
        *,
        state: str = DrainState.SOFT_DRAIN.value,
        chat_logged: bool = False,
    ) -> None:
        super().__init__(message)
        self.state = state
        self.chat_logged = bool(chat_logged)


@dataclass(frozen=True)
class Parked:
    """Durable receipt returned when a Class-N execution is parked during drain."""

    delivery_id: str
    state: str = "QUEUED"
    target_session_id: str = ""
    target_name: str = ""


def clamp_drain_timeout(value: float | int | None) -> float:
    if value is None:
        raw = float(DEFAULT_DRAIN_TIMEOUT_S)
    else:
        raw = float(value)
    if not math.isfinite(raw):
        raw = float(DEFAULT_DRAIN_TIMEOUT_S)
    return max(float(MIN_DRAIN_TIMEOUT_S), min(float(MAX_DRAIN_TIMEOUT_S), raw))


def backend_survives(session: Any, target: str = "web") -> bool:
    """Return True ONLY when `session`'s active turn explicitly survives restarting `target`.

    - Non-web targets (`target != "web"`, e.g. `"all"` or `"mux"`) always return False.
    - In-process compactions never survive a web restart.
    - AntigravityBackend survives web restart ONLY when v2.1 `detach` is negotiated
      with `detach_grace_s > 0` and an active detach-eligible mux step is running.
    - HubBackend survives web restart ONLY when actively `watching`/`finalizing` a run_id.
    """
    if target != "web":
        return False
    if bool(getattr(session, "_compacting", False)):
        return False
    backend = getattr(session, "_backend", None)
    if backend is None:
        return False
    survives_fn = getattr(backend, "survives_restart", None)
    if callable(survives_fn):
        try:
            return bool(survives_fn(target=target))
        except Exception:
            return False
    if getattr(session, "backend_type", "") == "hub" or type(backend).__name__ == "HubBackend":
        if not bool(getattr(backend, "_turn_active", False)):
            return False
        can_reattach = getattr(backend, "can_reattach", None)
        if callable(can_reattach):
            try:
                sidecar = can_reattach()
            except Exception:
                return False
            if (
                isinstance(sidecar, dict)
                and sidecar.get("phase") in ("watching", "finalizing")
                and bool(str(sidecar.get("run_id") or "").strip())
            ):
                return True
    return False


def _code_rev() -> str:
    global _CACHED_CODE_REV
    if _CACHED_CODE_REV is not None:
        return _CACHED_CODE_REV
    try:
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        _CACHED_CODE_REV = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception:
        _CACHED_CODE_REV = ""
    return _CACHED_CODE_REV


def _loop_time() -> float:
    try:
        return asyncio.get_running_loop().time()
    except RuntimeError:
        return time.monotonic()


def _session_generation(session: Any) -> str:
    return (
        f"session={session.id}|task={getattr(session, 'task_id', '')}|"
        f"branch={getattr(session, 'branch', '')}|"
        f"needs_switch={int(bool(getattr(session, 'needs_switch', False)))}"
    )


def get_drain_controller(manager: Any = None) -> "DrainController":
    if manager is None:
        from app.deps import manager as default_manager

        manager = default_manager
    drain = getattr(manager, "drain", None)
    if isinstance(drain, DrainController):
        return drain
    drain = DrainController(manager)
    try:
        setattr(manager, "drain", drain)
    except Exception:
        pass
    return drain


def is_draining(manager: Any = None) -> bool:
    if manager is None:
        from app.deps import manager as default_manager

        manager = default_manager
    drain = getattr(manager, "drain", None)
    if isinstance(drain, DrainController):
        if drain.state is not DrainState.OPEN:
            return True
    return bool(getattr(manager, "draining", False))


def drain_state(manager: Any = None) -> DrainState:
    if manager is None:
        from app.deps import manager as default_manager

        manager = default_manager
    drain = getattr(manager, "drain", None)
    if isinstance(drain, DrainController):
        if drain.state is not DrainState.OPEN:
            return drain.state
    if getattr(manager, "draining", False):
        return DrainState.COMMITTING
    return DrainState.OPEN


def admit_execution(
    session: Any,
    *,
    kind: Literal["new", "substep"] = "new",
    manager: Any = None,
) -> None:
    """Synchronous provider-execution admission gate (no awaits).

    - OPEN: pass all.
    - SOFT_DRAIN: pass `kind="substep"` (Class S/B), refuse `kind="new"` (Class N).
    - COMMITTING: refuse all.
    """
    state = drain_state(manager)
    if state is DrainState.OPEN:
        return
    if kind == "substep" and state is DrainState.SOFT_DRAIN:
        return
    name = getattr(session, "name", None) or str(session or "unknown")
    raise DrainingRefused(
        f"[{name}] Orchestra restart pending ({state.value}); execution parked",
        state=state.value,
    )


def record_provider_start(
    kind: Literal["new", "substep"] = "new",
    *,
    manager: Any = None,
) -> None:
    if manager is None:
        from app.deps import manager as default_manager

        manager = default_manager
    drain = getattr(manager, "drain", None)
    if isinstance(drain, DrainController):
        drain.record_provider_start(kind)


def notify_drain_settled(manager: Any = None) -> None:
    if manager is None:
        from app.deps import manager as default_manager

        manager = default_manager
    drain = getattr(manager, "drain", None)
    if isinstance(drain, DrainController):
        drain.notify_settled()


async def park_execution(
    session: Any,
    message: str | InjectedMessage,
    *,
    provenance: MessageProvenance,
    chat_logged: bool = False,
    origin_key: str | None = None,
    message_kind: str | None = None,
    source_session_id: str | None = None,
    source_principal: str = "platform:drain-park",
    source_name: str = "",
    source_scope: str | None = None,
) -> Parked:
    """Durably park a Class-N execution into `message_deliveries` (state=QUEUED, wake=False).

    Deterministic `uuid5(NS_DRAIN, origin_key)` prevents duplicate deliveries when keyed
    origins (TG update_id, bg job_id:outcome, timer fire, retry) re-enter parking.
    """
    from app.message_deliveries import accept_message_delivery

    if isinstance(message, InjectedMessage):
        text = message.text
        provenance = provenance or message.provenance
    else:
        text = str(message)
    delivery_id = (
        str(uuid.uuid5(NS_DRAIN, origin_key))
        if isinstance(origin_key, str) and origin_key.strip()
        else str(uuid.uuid4())
    )
    target_scope = str(getattr(session, "scope", "") or "")
    target_name = str(getattr(session, "name", "") or "")
    target_task_id = str(getattr(session, "task_id", "") or "")
    resource, status = await accept_message_delivery(
        delivery_id=delivery_id,
        source_session_id=source_session_id,
        source_principal=source_principal,
        source_name=source_name,
        source_scope=source_scope if source_scope is not None else target_scope,
        target_session_id=session.id,
        target_name=target_name,
        target_scope=target_scope,
        target_task_id=target_task_id,
        target_generation=_session_generation(session),
        message=text,
        rendered_message=text,
        message_kind=message_kind,
        wake=False,
        provenance=provenance,
        chat_logged=chat_logged,
    )
    if status not in {200, 202}:
        raise RuntimeError(
            f"drain park failed for {target_name or session.id}: {resource.get('error')}"
        )
    return Parked(
        delivery_id=delivery_id,
        state=str(resource.get("delivery_state") or "QUEUED"),
        target_session_id=session.id,
        target_name=target_name,
    )


class DrainController:
    """Single-owner event-loop state machine for Orchestra soft-drain & restart commit."""

    def __init__(self, manager: Any) -> None:
        self._manager = manager
        self._state: DrainState = DrainState.OPEN
        self._drain_id: str | None = None
        self._mode: str | None = None
        self._target: str = "web"
        self._reason: str = ""
        self._requested_by: str | None = None
        self._wake_request: dict[str, Any] | None = None
        self._started_at: str | None = None
        self._started_mono: float | None = None
        self._deadline_mono: float | None = None
        self._deadline_at: str | None = None
        self._drain_timeout_s: float = float(DEFAULT_DRAIN_TIMEOUT_S)
        self._settled_event: asyncio.Event | None = None
        self._waiter_task: asyncio.Task | None = None
        self._last_outcome: dict[str, Any] | None = None
        self._detached_surviving: list[str] = []
        self.provider_starts: dict[str, int] = {"new": 0, "substep": 0}
        self._task_registry: set[asyncio.Task] | None = None

    @property
    def state(self) -> DrainState:
        return self._state

    @property
    def drain_id(self) -> str | None:
        return self._drain_id

    @property
    def mode(self) -> str | None:
        return self._mode

    @property
    def target(self) -> str:
        return self._target

    @property
    def is_draining(self) -> bool:
        return self._state is not DrainState.OPEN

    @property
    def is_soft_draining(self) -> bool:
        return self._state is DrainState.SOFT_DRAIN

    @property
    def is_committing(self) -> bool:
        return self._state is DrainState.COMMITTING

    @property
    def waiter_task(self) -> asyncio.Task | None:
        return self._waiter_task

    @property
    def remaining_s(self) -> float | None:
        if self._state is DrainState.OPEN:
            return None
        if self._state is DrainState.COMMITTING:
            return 0.0
        if self._deadline_mono is None:
            return 0.0
        return max(0.0, self._deadline_mono - time.monotonic())

    def record_provider_start(self, kind: Literal["new", "substep"] = "new") -> None:
        key = "substep" if kind == "substep" else "new"
        self.provider_starts[key] = self.provider_starts.get(key, 0) + 1

    def notify_settled(self) -> None:
        ev = self._settled_event
        if ev is not None:
            ev.set()

    def cas_transition(
        self,
        expected_state: DrainState,
        expected_drain_id: str | None,
        new_state: DrainState,
    ) -> bool:
        """Synchronous event-loop compare-and-set on `(state, drain_id)`."""
        if self._state is not expected_state or self._drain_id != expected_drain_id:
            return False
        self._state = new_state
        return True

    def busy_entries(self, *, exclude_caller: bool = False) -> list[dict[str, Any]]:
        """Snapshot currently active work, annotating whether each entry survives `target`."""
        entries: list[dict[str, Any]] = []
        now_loop = _loop_time()
        now_wall = time.time()
        sessions = getattr(self._manager, "sessions", None) or {}
        for session in list(sessions.values()):
            name = getattr(session, "name", "")
            if exclude_caller and name == "Orchestra-orchestrator":
                continue
            status = getattr(session.status, "value", session.status)
            lifecycle_lock = getattr(session, "_lifecycle_lock", None)
            finished = getattr(session, "_turn_finished_event", None)
            compacting = bool(getattr(session, "_compacting", False))
            is_busy_flag = bool(getattr(session, "is_busy", False))
            lock_held = lifecycle_lock is not None and lifecycle_lock.locked()
            in_continuation = (
                status == "idle"
                and bool(getattr(session, "_turn_gen", 0))
                and finished is not None
                and not finished.is_set()
            )
            if not (status == "running" or is_busy_flag or compacting or lock_held or in_continuation):
                continue
            if compacting and getattr(session, "_compaction_started_at", None):
                turn_age_s = max(0.0, now_wall - float(session._compaction_started_at))
            elif getattr(session, "_turn_start", 0) and float(session._turn_start) > 0:
                turn_age_s = max(0.0, now_loop - float(session._turn_start))
            else:
                turn_age_s = 0.0
            kind = (
                "compaction"
                if compacting
                else ("orchestrator" if getattr(session, "is_orchestrator", False) else "worker")
            )
            survives = backend_survives(session, target=self._target) or (
                self._state is DrainState.COMMITTING and name in self._detached_surviving
            )
            entries.append(
                {
                    "session": name,
                    "session_id": str(getattr(session, "id", "") or ""),
                    "kind": kind,
                    "backend": str(getattr(session, "backend_type", "") or ""),
                    "turn_age_s": round(turn_age_s, 1),
                    "survives_target": bool(survives),
                    "_lock_only": bool(
                        lock_held and status != "running" and not compacting and not is_busy_flag
                    ),
                }
            )
        try:
            from app.acp_mux_client import external_acp_mux_enabled

            if not external_acp_mux_enabled():
                from app.acp_mux import active_mux_turns

                for mux_name in active_mux_turns():
                    entries.append(
                        {
                            "session": mux_name,
                            "session_id": "",
                            "kind": "acp_mux",
                            "backend": "antigravity",
                            "turn_age_s": 0.0,
                            "survives_target": False,
                            "_lock_only": False,
                        }
                    )
        except Exception:
            pass
        entries.sort(key=lambda item: item["session"])
        return entries

    def blocking_busy_entries(self, *, exclude_caller: bool = False) -> list[dict[str, Any]]:
        return [
            entry
            for entry in self.busy_entries(exclude_caller=exclude_caller)
            if not entry["survives_target"]
        ]

    def surviving_entries(self, *, exclude_caller: bool = False) -> list[dict[str, Any]]:
        return [
            entry
            for entry in self.busy_entries(exclude_caller=exclude_caller)
            if entry["survives_target"]
        ]

    def surviving_names(self, *, exclude_caller: bool = False) -> list[str]:
        names = {entry["session"] for entry in self.surviving_entries(exclude_caller=exclude_caller)}
        if self._state is DrainState.COMMITTING and self._detached_surviving:
            names.update(self._detached_surviving)
        return sorted(names)

    def busy_names(self, *, exclude_caller: bool = False) -> list[str]:
        return [entry["session"] for entry in self.blocking_busy_entries(exclude_caller=exclude_caller)]

    @staticmethod
    def _public_busy(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "session": e["session"],
                "kind": e["kind"],
                "backend": e["backend"],
                "turn_age_s": e["turn_age_s"],
                "survives_target": e["survives_target"],
            }
            for e in entries
        ]

    @staticmethod
    def parked_counts() -> dict[str, int]:
        counts = {"deliveries": 0, "mailbox": 0, "initial": 0, "restart_inbox": 0}
        try:
            from app import db

            with db._conn() as conn:
                for key, sql in (
                    (
                        "deliveries",
                        "SELECT COUNT(*) FROM message_deliveries WHERE state IN ('QUEUED','PREPARING')",
                    ),
                    (
                        "mailbox",
                        "SELECT COUNT(*) FROM mailbox WHERE delivered_at IS NULL",
                    ),
                    (
                        "initial",
                        "SELECT COUNT(*) FROM initial_deliveries WHERE state IN ('QUEUED','PREPARING')",
                    ),
                    (
                        "restart_inbox",
                        "SELECT COUNT(*) FROM restart_inbox WHERE delivered_at IS NULL AND failed_at IS NULL",
                    ),
                ):
                    try:
                        row = conn.execute(sql).fetchone()
                        counts[key] = int(row[0]) if row else 0
                    except Exception:
                        counts[key] = 0
        except Exception:
            pass
        return counts

    @staticmethod
    def process_info() -> dict[str, Any]:
        generation = ""
        started_at = ""
        try:
            from app import main as app_main

            generation = getattr(app_main, "_PROCESS_GENERATION", "")
            started_at = getattr(app_main, "_PROCESS_STARTED_AT", "")
        except Exception:
            pass
        return {
            "pid": os.getpid(),
            "generation": generation,
            "started_at": started_at,
            "code_rev": _code_rev(),
        }

    def drain_header_value(self) -> str | None:
        if self._state is DrainState.OPEN:
            return None
        if self._state is DrainState.COMMITTING:
            return "state=committing;remaining_s=0"
        rem = self.remaining_s
        secs = max(0, int(math.ceil(rem))) if rem is not None else 0
        return f"state={self._state.value};remaining_s={secs}"

    def status_payload(self) -> dict[str, Any]:
        pending = self._state is not DrainState.OPEN
        busy_raw = self.busy_entries() if pending else []
        blocking_raw = [b for b in busy_raw if not b["survives_target"]]
        surviving_names = {b["session"] for b in busy_raw if b["survives_target"]}
        if self._state is DrainState.COMMITTING and self._detached_surviving:
            surviving_names.update(self._detached_surviving)
        waiting_on = [b["session"] for b in blocking_raw]
        rem = self.remaining_s
        return {
            # V-1413 preserved keys
            "pending": pending,
            "requested_by": self._requested_by if pending else None,
            "waiting_on": waiting_on,
            "started_at": self._started_at if pending else None,
            "reason": self._reason if pending else "",
            "committing": self._state is DrainState.COMMITTING,
            # PR-1B / PR-2C additive keys
            "state": self._state.value,
            "drain_id": self._drain_id if pending else None,
            "mode": self._mode if pending else None,
            "target": self._target,
            "deadline_at": self._deadline_at if pending else None,
            "remaining_s": round(rem, 1) if rem is not None else None,
            "busy": self._public_busy(blocking_raw),
            "surviving": sorted(surviving_names),
            "parked": self.parked_counts(),
            "last_outcome": self._last_outcome,
            "process": self.process_info(),
        }

    def begin_committing(self, *, reason: str | None = None) -> None:
        """Enter COMMITTING synchronously (used by `manager.begin_drain()` & force paths)."""
        prev_state = self._state
        waiter = self._waiter_task
        self._waiter_task = None
        if prev_state is DrainState.OPEN:
            self._drain_id = uuid.uuid4().hex[:12]
            self._started_at = datetime.now(timezone.utc).isoformat()
            self._started_mono = time.monotonic()
            self._deadline_mono = self._started_mono
            self._deadline_at = self._started_at
            self._mode = self._mode or "force"
            self.provider_starts = {"new": 0, "substep": 0}
        if reason is not None:
            self._reason = reason
        self._state = DrainState.COMMITTING
        if waiter is not None and not waiter.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if waiter is not current:
                waiter.cancel()

    def reset_to_open(self, *, outcome: dict[str, Any] | None = None) -> bool:
        """Synchronously transition back to OPEN; returns True if a drain was active."""
        was_draining = self._state is not DrainState.OPEN
        waiter = self._waiter_task
        self._waiter_task = None
        self._state = DrainState.OPEN
        self._drain_id = None
        self._mode = None
        self._reason = ""
        self._requested_by = None
        self._wake_request = None
        self._started_at = None
        self._started_mono = None
        self._deadline_mono = None
        self._deadline_at = None
        self._settled_event = None
        self._detached_surviving = []
        if outcome is not None:
            self._last_outcome = outcome
        if waiter is not None and not waiter.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if waiter is not current:
                waiter.cancel()
        return was_draining

    def rearm_durable_queues(self) -> None:
        """Wake every durable queue that parked work during drain (live reopen, no orphan kill)."""
        # Initial tasks precede direct messages (matching boot order & quota_queue).
        try:
            from app.initial_deliveries import resume_queued_initial_deliveries

            resume_queued_initial_deliveries()
        except Exception as error:
            logger.warning("initial delivery wake after drain reopen failed: %s", err_text(error))

        try:
            from app.message_deliveries import resume_queued_message_deliveries

            resume_queued_message_deliveries()
        except Exception as error:
            logger.warning("message delivery wake after drain reopen failed: %s", err_text(error))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            try:
                from app import mailbox

                task = loop.create_task(
                    mailbox.recover_event_wakes(self._manager),
                    name="drain-reopen-mailbox-wakes",
                )
                task.add_done_callback(_log_reopen_task_error)
            except Exception as error:
                logger.warning("mailbox event wake after drain reopen failed: %s", err_text(error))

        try:
            from app import main as app_main

            # When mutating admission was closed (COMMITTING abort), open_mutating_admission()
            # already schedules restart_inbox_drain once. Only schedule here if admission
            # remained open (SOFT_DRAIN cancel / graceful timeout).
            if app_main.mutating_admission_open():
                app_main.schedule_restart_inbox_drain()
        except Exception as error:
            logger.warning("restart_inbox wake after drain reopen failed: %s", err_text(error))

    def _call_manager_end_drain_if_custom(self) -> None:
        """If a test substituted a stub manager with a mock end_drain, notify it cleanly."""
        from app.manager import SessionManager

        if isinstance(self._manager, SessionManager):
            return
        end_drain = getattr(self._manager, "end_drain", None)
        if callable(end_drain):
            try:
                end_drain()
            except Exception as error:
                logger.warning("stub manager.end_drain failed: %s", err_text(error))

    def cancel(self) -> dict[str, Any]:
        """Cancel an active SOFT_DRAIN via synchronous CAS; refuse if COMMITTING; idempotent if OPEN."""
        if self._state is DrainState.OPEN:
            return {"ok": True, "cancelled": False, "status": "none", "state": DrainState.OPEN.value}
        if self._state is DrainState.COMMITTING:
            return {
                "ok": True,
                "cancelled": False,
                "status": "committing",
                "state": DrainState.COMMITTING.value,
                "drain_id": self._drain_id,
            }
        drain_id = self._drain_id
        outcome = {
            "result": "cancelled",
            "drain_id": drain_id,
            "mode": self._mode,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if not self.cas_transition(DrainState.SOFT_DRAIN, drain_id, DrainState.OPEN):
            return {
                "ok": True,
                "cancelled": False,
                "status": self._state.value,
                "state": self._state.value,
                "drain_id": self._drain_id,
            }
        waiter = self._waiter_task
        self._waiter_task = None
        self._drain_id = None
        self._mode = None
        self._reason = ""
        self._requested_by = None
        self._wake_request = None
        self._started_at = None
        self._started_mono = None
        self._deadline_mono = None
        self._deadline_at = None
        self._settled_event = None
        self._detached_surviving = []
        self._last_outcome = outcome
        if waiter is not None and not waiter.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if waiter is not current:
                waiter.cancel()
        self._call_manager_end_drain_if_custom()
        self.rearm_durable_queues()
        return {
            "ok": True,
            "cancelled": True,
            "status": "cancelled",
            "state": DrainState.OPEN.value,
            "drain_id": drain_id,
        }

    def arm_soft_drain(
        self,
        *,
        reason: str = "",
        mode: str = "graceful",
        drain_timeout_s: float | int = DEFAULT_DRAIN_TIMEOUT_S,
        target: str = "web",
        requested_by: str | None = None,
        wake_request: dict[str, Any] | None = None,
        on_commit: Callable[[str, list[dict[str, Any]], dict[str, Any] | None], Awaitable[dict[str, Any]]],
        on_timeout_open: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        task_registry: set[asyncio.Task] | None = None,
    ) -> dict[str, Any]:
        """Arm (or update) SOFT_DRAIN synchronously and launch the event-driven waiter."""
        if mode not in ("graceful", "drain_then_force"):
            raise ValueError(f"unsupported soft-drain mode: {mode!r}")

        if self._state is DrainState.COMMITTING:
            return {
                "ok": True,
                "status": "restarting",
                "state": DrainState.COMMITTING.value,
                "drain_id": self._drain_id,
                "message": "Restart already in progress.",
            }

        if self._state is DrainState.SOFT_DRAIN:
            self._reason = reason
            if self._wake_request is not None:
                self._wake_request["reason"] = reason
            if mode == "drain_then_force" and self._mode == "graceful":
                self._mode = "drain_then_force"
            busy = self.busy_names()
            return self._armed_response(busy)

        # Synchronous OPEN -> SOFT_DRAIN seal (no awaits!)
        drain_id = uuid.uuid4().hex[:12]
        timeout_s = clamp_drain_timeout(drain_timeout_s)
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        self._state = DrainState.SOFT_DRAIN
        self._drain_id = drain_id
        self._mode = mode
        self._target = target or "web"
        self._reason = reason
        self._wake_request = dict(wake_request) if wake_request is not None else None
        self._requested_by = requested_by or (
            self._wake_request.get("session_name") if self._wake_request else None
        )
        self._started_at = now_utc.isoformat()
        self._started_mono = now_mono
        self._deadline_mono = now_mono + timeout_s
        self._deadline_at = datetime.fromtimestamp(
            now_utc.timestamp() + timeout_s, timezone.utc
        ).isoformat()
        self._drain_timeout_s = timeout_s
        self.provider_starts = {"new": 0, "substep": 0}
        self._settled_event = asyncio.Event()
        self._task_registry = task_registry

        task = asyncio.create_task(
            self._wait_for_drain(drain_id, on_commit, on_timeout_open),
            name=f"soft-drain:{drain_id}",
        )
        self._waiter_task = task
        if task_registry is not None:
            task_registry.add(task)
            task.add_done_callback(task_registry.discard)

        def _cleanup_on_cancel(done: asyncio.Task) -> None:
            if done.cancelled() and self._drain_id == drain_id and self._state is DrainState.SOFT_DRAIN:
                self.reset_to_open(
                    outcome={
                        "result": "cancelled",
                        "drain_id": drain_id,
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                )

        task.add_done_callback(_cleanup_on_cancel)
        busy = self.busy_names()
        return self._armed_response(busy)

    def _armed_response(self, busy: list[str]) -> dict[str, Any]:
        requester = self._requested_by
        if requester and busy == [requester]:
            message = (
                "Soft-drain armed: new turns are durably parked; will restart as soon as "
                "your turn finishes and all agents are idle."
            )
        elif busy:
            message = (
                f"Soft-drain armed: new turns are durably parked; waiting for busy agents "
                f"to settle ({busy})."
            )
        else:
            message = "Soft-drain armed: no busy agents; committing restart immediately."
        return {
            "ok": True,
            "status": "waiting_for_idle",
            "state": self._state.value,
            "drain_id": self._drain_id,
            "mode": self._mode,
            "target": self._target,
            "busy_agents": busy,
            "surviving": self.surviving_names(),
            "reason": self._reason,
            "armed_at": self._started_at,
            "deadline_at": self._deadline_at,
            "remaining_s": round(self.remaining_s or 0.0, 1),
            "wait_for_idle": True,
            "message": message,
        }

    async def _wait_for_drain(
        self,
        drain_id: str,
        on_commit: Callable[[str, list[dict[str, Any]], dict[str, Any] | None], Awaitable[dict[str, Any]]],
        on_timeout_open: Callable[[dict[str, Any]], Awaitable[None]] | None,
    ) -> None:
        try:
            while True:
                if self._state is not DrainState.SOFT_DRAIN or self._drain_id != drain_id:
                    return
                blocking = self.blocking_busy_entries()
                if not blocking:
                    wake_req = dict(self._wake_request) if self._wake_request is not None else None
                    mode = self._mode
                    surviving = self.surviving_names()
                    waited_s = round(max(0.0, time.monotonic() - (self._started_mono or time.monotonic())), 3)
                    if not self.cas_transition(DrainState.SOFT_DRAIN, drain_id, DrainState.COMMITTING):
                        return
                    self._last_outcome = {
                        "result": "committed",
                        "drain_id": drain_id,
                        "mode": mode,
                        "at": datetime.now(timezone.utc).isoformat(),
                        "cut_names": [],
                        "surviving": surviving,
                        "waited_s": waited_s,
                    }
                    await self._run_commit(drain_id, [], wake_req, on_commit)
                    return

                remaining = (self._deadline_mono or 0.0) - time.monotonic()
                if remaining <= 0:
                    await self._handle_deadline(drain_id, blocking, on_commit, on_timeout_open)
                    return

                ev = self._settled_event
                if ev is None:
                    return
                ev.clear()
                # Re-check after clear so a notify_settled() right before clear is never lost.
                if not self.blocking_busy_entries():
                    continue
                needs_short_poll = any(
                    entry["kind"] == "acp_mux" or entry.get("_lock_only")
                    for entry in blocking
                )
                wait_s = min(remaining, 0.05) if needs_short_poll else remaining
                try:
                    await asyncio.wait_for(ev.wait(), timeout=max(0.001, wait_s))
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            if self._drain_id == drain_id and self._state is DrainState.SOFT_DRAIN:
                self.reset_to_open(
                    outcome={
                        "result": "cancelled",
                        "drain_id": drain_id,
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            raise
        except Exception:
            logger.exception("soft-drain waiter failed for drain_id=%s", drain_id)
            if self._drain_id == drain_id and self._state is not DrainState.OPEN:
                self.reset_to_open(
                    outcome={
                        "result": "error",
                        "drain_id": drain_id,
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                self._call_manager_end_drain_if_custom()
                self.rearm_durable_queues()
        finally:
            if self._waiter_task is asyncio.current_task():
                self._waiter_task = None

    async def _handle_deadline(
        self,
        drain_id: str,
        blocking: list[dict[str, Any]],
        on_commit: Callable[[str, list[dict[str, Any]], dict[str, Any] | None], Awaitable[dict[str, Any]]],
        on_timeout_open: Callable[[dict[str, Any]], Awaitable[None]] | None,
    ) -> None:
        wake_req = dict(self._wake_request) if self._wake_request is not None else None
        mode = self._mode
        reason = self._reason
        waited_s = round(max(0.0, time.monotonic() - (self._started_mono or time.monotonic())), 3)
        holders = self._public_busy(blocking)

        if mode == "drain_then_force":
            surviving = self.surviving_names()
            if not self.cas_transition(DrainState.SOFT_DRAIN, drain_id, DrainState.COMMITTING):
                return
            self._last_outcome = {
                "result": "committed_forced_after_timeout",
                "drain_id": drain_id,
                "mode": mode,
                "at": datetime.now(timezone.utc).isoformat(),
                "cut_names": [h["session"] for h in holders],
                "surviving": surviving,
                "holders": holders,
                "waited_s": waited_s,
            }
            await self._run_commit(drain_id, blocking, wake_req, on_commit)
            return

        # mode == "graceful": fail-open back to OPEN, re-arm all queues, report holders.
        if not self.cas_transition(DrainState.SOFT_DRAIN, drain_id, DrainState.OPEN):
            return
        outcome = {
            "result": "timed_out_open",
            "drain_id": drain_id,
            "mode": "graceful",
            "at": datetime.now(timezone.utc).isoformat(),
            "holders": holders,
            "waited_s": waited_s,
            "reason": reason,
        }
        self._drain_id = None
        self._mode = None
        self._reason = ""
        self._requested_by = None
        self._wake_request = None
        self._started_at = None
        self._started_mono = None
        self._deadline_mono = None
        self._deadline_at = None
        self._settled_event = None
        self._detached_surviving = []
        self._last_outcome = outcome
        self._call_manager_end_drain_if_custom()
        self.rearm_durable_queues()
        logger.warning(
            "graceful soft-drain %s timed out after %.1fs; reopened OPEN (holders=%s)",
            drain_id,
            waited_s,
            [h["session"] for h in holders],
        )
        if on_timeout_open is not None:
            try:
                await on_timeout_open(
                    {
                        **outcome,
                        "wake_request": wake_req,
                    }
                )
            except Exception as error:
                logger.warning(
                    "graceful drain timeout notification failed for %s: %s",
                    drain_id,
                    err_text(error),
                )

    async def detach_surviving_sessions(self) -> list[str]:
        """Detach surviving backends cleanly during COMMITTING instead of cancelling turns."""
        if self._target != "web":
            return []
        sessions = getattr(self._manager, "sessions", None) or {}
        detached: list[str] = []
        for session in list(sessions.values()):
            if not backend_survives(session, target=self._target):
                continue
            name = str(getattr(session, "name", "") or "")
            backend = getattr(session, "_backend", None)
            detach_fn = getattr(backend, "detach", None)
            if callable(detach_fn):
                try:
                    ok = await detach_fn()
                    if ok is not False and name:
                        detached.append(name)
                except Exception as exc:
                    logger.warning("surviving backend detach failed for %s: %s", name, err_text(exc))
            elif name:
                detached.append(name)
        detached.sort()
        self._detached_surviving = detached
        if isinstance(self._last_outcome, dict):
            merged = sorted(set(self._last_outcome.get("surviving") or ()) | set(detached))
            self._last_outcome["surviving"] = merged
        return detached

    async def _run_commit(
        self,
        drain_id: str,
        remaining_busy: list[dict[str, Any]],
        wake_req: dict[str, Any] | None,
        on_commit: Callable[[str, list[dict[str, Any]], dict[str, Any] | None], Awaitable[dict[str, Any]]],
    ) -> None:
        try:
            await self.detach_surviving_sessions()
            outcome = await on_commit(drain_id, remaining_busy, wake_req)
            if isinstance(outcome, dict) and outcome.get("ok") is False:
                if self._drain_id == drain_id and self._state is DrainState.COMMITTING:
                    self.reset_to_open(
                        outcome={
                            "result": "commit_failed",
                            "drain_id": drain_id,
                            "at": datetime.now(timezone.utc).isoformat(),
                            "reason": str(outcome.get("reason") or "commit failed"),
                        }
                    )
                    self._call_manager_end_drain_if_custom()
                    self.rearm_durable_queues()
        except Exception as error:
            logger.exception("soft-drain commit callback failed for drain_id=%s", drain_id)
            if self._drain_id == drain_id and self._state is DrainState.COMMITTING:
                self.reset_to_open(
                    outcome={
                        "result": "commit_failed",
                        "drain_id": drain_id,
                        "at": datetime.now(timezone.utc).isoformat(),
                        "reason": err_text(error),
                    }
                )
                self._call_manager_end_drain_if_custom()
                self.rearm_durable_queues()


def _log_reopen_task_error(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.warning("drain reopen background wake failed: %s", err_text(error))
