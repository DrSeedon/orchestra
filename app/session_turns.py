"""TurnManager — turn lifecycle system over AgentSession state.

Turn generation, auto-report, and turn-end processing.
"""

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app import background_turns
from app.db import run_write, turn_usage_add
from app.harness_guards import CacheBustDetector
from app.usage_contract import AggregateUsage, DeferredContext, usage_for_runtime
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.session_state import AgentStatus, DeliveryDeferred

if TYPE_CHECKING:
    from app.session import AgentSession


logger = logging.getLogger("app.session")

PRICE_MAY_BE_UNDERSTATED_MARKER = "[price_may_be_understated]"
REQUEST_TOO_LARGE = "request_too_large"
_RUNTIME_ERROR_CODES = frozenset({
    "error", "protocol", "protocol_error", "rate_limit", "reader_failure", "server_error",
})
TOOL_WAIT_WARNING_SECONDS = 60
STEER_RECOVERY_RETRY_DELAYS = (1.0, 5.0, 30.0)
# One-second checks for a deferred mailbox batch, beyond the 660 s compact budget.
MAILBOX_DEFER_POLLS = 900
_CHAT_SHOWN_RECOVERY_SUBTYPES = frozenset({
    "direct_message_recovery", "codex_steer_backup", "codex_steer_backup_pending",
    "codex_turn_end_hold", "acp_steer_backup_pending",
})
# 02.11 (research: steers stretch a turn from ~15 s to 600-3500 s and delay the owner's
# reply): an orchestrator's running turn does not take agent and background input
# (cron included) as steers; the mailbox gives it to the turn end. Escapes keep anything
# from starving on Codex: escalation, age, or backlog steer the held block first.
# Parent directives and explicit urgent steers bypass ordinary report buffering.
TURN_END_HOLD_ORIGINS = frozenset({"agent", "background_task"})
TURN_END_HOLD_STRICT_RUNTIMES = frozenset({"antigravity", "claude"})
ACP_PLATFORM_TURN_END_HOLD = frozenset({
    "bug_report", "undelivered", "message_delivery_failed", "timer",
    "cron", "cron_command", "cron_command_timeout",
})
TURN_END_HOLD_MAX_TURN_SECONDS = 600
TURN_END_HOLD_MAX_WAITING = 8

# P1-2 ("Hands Off Main"): non-orchestrator workers and watchdogs woken without a direct
# owner message (cron, timer, webhook, cron_command, external Event Inbox) run under
# unattended shell policy. Orchestrators (is_orchestrator=True) are NEVER restricted here
# so owner standing approvals (25.11.2026 & 03.12.2026) keep working uninterrupted.
UNATTENDED_PROVENANCE_ORIGINS = frozenset({"background_task"})
UNATTENDED_PROVENANCE_SUBTYPES = frozenset({
    "cron",
    "cron_command",
    "cron_command_timeout",
    "timer",
    "webhook",
    "inbox_event",
})


def is_request_too_large(event: AgentEvent) -> bool:
    return event.metadata.get("ok") is False and event.metadata.get("stop_reason") == REQUEST_TOO_LARGE


def _free_turn_cost_summary(api_equivalent: object) -> str:
    if type(api_equivalent) not in (int, float):
        return "free"
    try:
        amount = float(api_equivalent)
    except OverflowError:
        return "free"
    if not 0 < amount < math.inf:
        return "free"
    display = f"{amount:.2f}" if 0.01 <= amount < 1e6 else f"{amount:.4g}"
    return f"free · ~${display} API eq"


def _is_superior_orchestrator_sender(s: "AgentSession", provenance: MessageProvenance) -> bool:
    """Recognize top-down directives using the recipient's active scope hierarchy."""
    if provenance.origin != "agent" or not provenance.senders:
        return False
    parent_name = getattr(s, "parent_name", "")
    parent_id = getattr(s, "parent_id", "")
    if not (parent_name or parent_id):
        return False
    if parent_name in provenance.senders or "Orchestra-orchestrator" in provenance.senders:
        return True
    scope = getattr(s, "scope", "")
    if not scope:
        return False
    try:
        from app import db

        # One snapshot for the whole walk. Prefer stable parent IDs when available.
        with db._conn() as conn:
            rows = conn.execute(
                """SELECT id, name, parent_id, parent_name FROM sessions
                   WHERE scope=? AND is_orchestrator=1 AND status NOT IN ('archived', 'closed')""",
                (scope,),
            ).fetchall()
        by_name = {row["name"]: row for row in rows}
        by_id = {row["id"]: row for row in rows}
        for sender in provenance.senders:
            row = by_name.get(sender)
            if row and not (row["parent_id"] or row["parent_name"]):
                return True
        for _ in range(5):
            parent = by_id.get(parent_id) if parent_id else by_name.get(parent_name)
            if not parent:
                break
            if parent["name"] in provenance.senders:
                return True
            parent_id, parent_name = parent["parent_id"], parent["parent_name"]
    except Exception as error:
        logger.warning("Cannot resolve orchestrator ancestry for %s: %s", scope, error)
    return False


def _steer_with_held_messages(s: "AgentSession", reason: str) -> tuple[str | None, str]:
    """A missing mailbox must never prevent an immediate steer."""
    name = getattr(s, "name", "")
    scope = getattr(s, "scope", "")
    if name and scope:
        try:
            from app import mailbox

            if mailbox.count_steerable_turn_end_holds(name, scope) > 0:
                return "flush", reason
        except Exception as error:
            logger.warning("[%s] turn-end hold check failed on %s: %s", name, reason, error)
    return None, ""


def is_unattended_provenance(
    provenance: MessageProvenance | None,
    *,
    owner_initiated: bool = False,
) -> bool:
    """Return True when turn provenance is an unattended trigger without direct owner input."""
    if owner_initiated or provenance is None:
        return False
    origin = (getattr(provenance, "origin", "") or "").strip().lower()
    if origin == "user":
        return False
    if origin in UNATTENDED_PROVENANCE_ORIGINS:
        return True
    subtype = (getattr(provenance, "subtype", "") or "").strip().lower()
    orig_subtype = (getattr(provenance, "orig_subtype", "") or "").strip().lower()
    if subtype in UNATTENDED_PROVENANCE_SUBTYPES or orig_subtype in UNATTENDED_PROVENANCE_SUBTYPES:
        return True
    if "webhook" in subtype or "webhook" in orig_subtype:
        return True
    return False


def should_enforce_unattended_guard(
    session: "AgentSession",
    provenance: MessageProvenance | None = None,
    *,
    owner_initiated: bool = False,
) -> bool:
    """Enforce Hands Off Main strictly on unattended turns of non-orchestrator workers/watchdogs."""
    if getattr(session, "is_orchestrator", False):
        return False
    return is_unattended_provenance(provenance, owner_initiated=owner_initiated)

# Leave room for the CLI's own compaction and any in-flight context growth.
CRITICAL_AUTO_COMPACT_PCT = 95
ANTIGRAVITY_AUTO_COMPACT_PCT = 85
ANTIGRAVITY_HOT_COMPACT_PCT = ANTIGRAVITY_AUTO_COMPACT_PCT
CLI_AUTO_COMPACT_SAFETY_MARGIN_PCT = 1
# V-995: a resumed Claude session gets the whole refreshed system prompt prepended to the
# next message and the CLI re-attaches the instruction files on top. Measured on the
# katya-work incident: ~934K live tokens + ~66K of this = "Prompt is too long" on a 1M window
# while the displayed context stayed 93%. Bytes/2 over-counts Latin and fits Cyrillic.
INJECTION_BYTES_PER_TOKEN = 2
INJECTION_RESERVE_PCT = 4
# Incident 02.11 (seedon-orchestrator): Codex compacted ~785k tokens INSIDE a user turn
# for ~4 min, the owner pressed Stop and every replayed turn started it again. Orchestra
# compacts the thread between turns once it reaches this share of Codex's own limit.
CODEX_PRE_LIMIT_COMPACT_PCT = 85
# A failed (or useless) native compaction is not retried on every following turn end.
CODEX_PRE_LIMIT_COMPACT_COOLDOWN_SECONDS = 15 * 60


def injection_overflows_context(s: "AgentSession", incoming_chars: int) -> bool:
    """True when the next send would not fit the window and must be preceded by compaction."""
    tokens = s._last_context.get("total_tokens") or 0
    max_tokens = s._last_context.get("max_tokens") or 0
    if not s._last_context.get("known") or tokens <= 0 or max_tokens <= 0:
        return False
    extra = incoming_chars // INJECTION_BYTES_PER_TOKEN
    return tokens + extra + max_tokens * INJECTION_RESERVE_PCT // 100 >= max_tokens


def _auto_compact_threshold_pct(s: "AgentSession") -> int:
    """Return our threshold, staying ahead of the CLI threshold when known."""
    threshold = CRITICAL_AUTO_COMPACT_PCT
    if getattr(s, "backend_type", "") == "antigravity" or str(getattr(s, "model", "")).startswith("antigravity/"):
        threshold = min(threshold, ANTIGRAVITY_AUTO_COMPACT_PCT)
    cli_tokens = s._last_context.get("auto_compact_threshold")
    max_tokens = s._last_context.get("max_tokens")
    if isinstance(cli_tokens, bool) or isinstance(max_tokens, bool):
        return threshold
    try:
        cli_tokens = int(cli_tokens or 0)
        max_tokens = int(max_tokens or 0)
    except (TypeError, ValueError, OverflowError):
        return threshold
    if cli_tokens <= 0 or max_tokens <= 0:
        return threshold
    cli_pct = math.ceil(cli_tokens * 100 / max_tokens)
    return max(0, min(threshold, cli_pct - CLI_AUTO_COMPACT_SAFETY_MARGIN_PCT))


def _codex_pre_limit_threshold(s: "AgentSession") -> tuple[int, int, int] | None:
    """(context tokens, Codex auto-compact limit, our threshold) when all are known."""
    if getattr(s, "backend_type", "") != "codex" or not s._last_context.get("known"):
        return None
    limit = getattr(s._backend, "auto_compact_token_limit", None)
    tokens = s._last_context.get("total_tokens")
    if (type(limit) is not int or limit <= 0
            or type(tokens) is not int or tokens < 0):
        return None
    return tokens, limit, limit * CODEX_PRE_LIMIT_COMPACT_PCT // 100


def _render_mailbox(items: list[dict]) -> str:
    from app.mailbox import format_event_batch
    # Native steer replays and turn-end holds have a frozen wire transcript.
    # A new inbox event always opts the complete batch into structured delivery.
    subtypes = {item["provenance"].subtype for item in items}
    legacy_replay = bool(subtypes & {
        "codex_steer_backup", "codex_steer_backup_pending",
        "direct_message_recovery", "codex_turn_end_hold", "acp_steer_backup_pending",
    }) and not bool(subtypes & {"timer", "approval", "inbox_event"})
    return format_event_batch(items, structured=not legacy_replay)


def _is_owner_row(item: dict) -> bool:
    from app.session import _is_owner_direct_message

    return _is_owner_direct_message(item["provenance"])


def _owner_first(items: list[dict]) -> list[dict]:
    """Owner rows first, then the rest; each part keeps its arrival order."""
    return ([m for m in items if _is_owner_row(m)]
            + [m for m in items if not _is_owner_row(m)])


def _mailbox_provenance(queued: list[dict]) -> MessageProvenance:
    origins = {m["provenance"].origin for m in queued}
    senders = tuple(dict.fromkeys(
        sender
        for message in queued
        for sender in message["provenance"].senders
    ))
    orig_subtype = ""
    if not any(_is_owner_row(m) for m in queued):
        for message in queued:
            prov = message["provenance"]
            for candidate in (prov.subtype, prov.orig_subtype):
                low = (candidate or "").strip().lower()
                if low and (low in UNATTENDED_PROVENANCE_SUBTYPES or "webhook" in low):
                    orig_subtype = candidate
                    break
            if orig_subtype:
                break
    return MessageProvenance(
        origin=next(iter(origins)) if len(origins) == 1 else "unknown",
        senders=senders,
        subtype="mailbox" if len(origins) == 1 else "mailbox_mixed",
        ref=f"mailbox:{queued[0]['id']}-{queued[-1]['id']}",
        orig_subtype=orig_subtype,
    )


def _unknown_quota_state() -> dict:
    return {
        "quota_five_hour_pct": None,
        "quota_seven_day_pct": None,
        "quota_primary_pct": None,
        "quota_sampled_at": None,
    }


def _unknown_quota_snapshot() -> dict:
    return {"state": _unknown_quota_state(), "display": ()}


def _window_label(provider: str, window: object, fallback: str) -> str:
    minutes = window.get("window_minutes") if isinstance(window, dict) else None
    if isinstance(minutes, int) and minutes > 0:
        if minutes % 1440 == 0:
            span = f"{minutes // 1440}d"
        elif minutes % 60 == 0:
            span = f"{minutes // 60}h"
        else:
            span = f"{minutes}m"
    else:
        span = fallback
    return f"{provider} {span}"


def _cached_quota_snapshot(
    runtime: str,
    model: str,
    *,
    now: float | None = None,
) -> dict:
    """Select one fresh runtime cache for both DB columns and turn-end text."""
    if model.startswith("hub-"):
        return _unknown_quota_snapshot()
    from app.models import provider_account_for_model

    if provider_account_for_model(model):
        # Isolated Claude profile / provider account: the personal quota caches
        # describe a different subscription, so they are never reported here.
        return _unknown_quota_snapshot()
    from app.routes import system

    if runtime in {"claude", "anthropic"}:
        cache = system._usage_cache
        data = cache.get("data")
        if not isinstance(data, dict):
            return _unknown_quota_snapshot()
        five_hour = data.get("five_hour")
        seven_day = data.get("seven_day")
        windows = {
            "quota_five_hour_pct": five_hour,
            "quota_seven_day_pct": seven_day,
            "quota_primary_pct": None,
        }
        display = (("Claude 5h", five_hour), ("Claude 7d", seven_day))
    elif runtime in {"codex", "codex_spark"}:
        cache = system._codex_usage_cache
        data = cache.get("data")
        if not isinstance(data, dict):
            return _unknown_quota_snapshot()
        is_spark = runtime == "codex_spark" or model == "gpt-5.3-codex-spark"
        if is_spark:
            data = data.get("spark")
        if not isinstance(data, dict):
            return _unknown_quota_snapshot()
        primary = data.get("primary")
        secondary = data.get("secondary")
        windows = {
            "quota_five_hour_pct": None,
            "quota_seven_day_pct": None,
            "quota_primary_pct": primary,
        }
        provider = "Spark" if is_spark else "Codex"
        display = (
            (_window_label(provider, primary, "primary"), primary),
            (_window_label(provider, secondary, "secondary"), secondary),
        )
    elif runtime == "grok":
        cache = system._grok_usage_cache
        data = cache.get("data")
        if not isinstance(data, dict):
            return _unknown_quota_snapshot()
        primary = data.get("primary")
        windows = {
            "quota_five_hour_pct": None,
            "quota_seven_day_pct": None,
            "quota_primary_pct": primary,
        }
        display = ((_window_label("Grok", primary, "primary"), primary),)
    elif runtime == "antigravity":
        from app.backend_antigravity import QUOTA_BUCKETS
        from app.quota_gate import quota_bucket_for_model

        cache = system._antigravity_usage_cache
        data = cache.get("data")
        if not isinstance(data, dict):
            return _unknown_quota_snapshot()
        pool = quota_bucket_for_model(model)
        _, group_label, weekly_key, five_h_key = next(group for group in QUOTA_BUCKETS if group[0] == pool)
        five_h_data = cache.get("five_hour") if isinstance(cache.get("five_hour"), dict) else {}

        def _agy_win(bucket, minutes):
            if not isinstance(bucket, dict):
                return None
            frac = bucket.get("remaining_fraction")
            if (
                isinstance(frac, bool)
                or not isinstance(frac, (int, float))
                or not math.isfinite(frac)
                or not 0 <= frac <= 1
            ):
                return None
            return {
                "utilization": (1.0 - frac) * 100.0,
                "window_minutes": minutes,
                "resets_at": bucket.get("reset_time"),
            }

        five_hour = _agy_win(five_h_data.get(five_h_key), 300)
        seven_day = _agy_win(data.get(weekly_key), 10080)
        windows = {
            "quota_five_hour_pct": five_hour,
            "quota_seven_day_pct": seven_day,
            "quota_primary_pct": None,
        }
        display = tuple(
            (lbl, win)
            for lbl, win in ((f"{group_label} 5h", five_hour), (f"{group_label} 7d", seven_day))
            if win is not None
        )
    else:
        return _unknown_quota_snapshot()

    sampled_ts = cache.get("ts")
    if (
        isinstance(sampled_ts, bool)
        or not isinstance(sampled_ts, (int, float))
        or not math.isfinite(sampled_ts)
    ):
        return _unknown_quota_snapshot()
    checked_at = time.time() if now is None else now
    age = checked_at - sampled_ts
    if not math.isfinite(age) or age < 0 or age >= system._USAGE_CACHE_TTL:
        return _unknown_quota_snapshot()

    state = _unknown_quota_state()
    for column, window in windows.items():
        value = window.get("utilization") if isinstance(window, dict) else None
        if (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
            and 0 <= value <= 100
        ):
            state[column] = value
    if all(value is None for key, value in state.items() if key != "quota_sampled_at"):
        return _unknown_quota_snapshot()
    try:
        state["quota_sampled_at"] = datetime.fromtimestamp(
            sampled_ts, timezone.utc,
        ).isoformat()
    except (OSError, OverflowError, ValueError):
        return _unknown_quota_snapshot()
    return {"state": state, "display": display}


def _cached_quota_state(
    runtime: str,
    model: str,
    *,
    now: float | None = None,
) -> dict:
    return _cached_quota_snapshot(runtime, model, now=now)["state"]


class TurnManager:
    def __init__(self, s: "AgentSession") -> None:
        self.s = s
        self._cache_bust = CacheBustDetector()
        self._turn_mailbox_lock = asyncio.Lock()
        self._job_inputs: tuple[MessageProvenance, ...] = ()
        self._handoff_ids: set[str] = set()
        self._handoff_failed = False
        self.rate_retry_pending = False
        self._job_failure_handled = False
        self._reported_runtime_errors: set[str] = set()
        # A persistent stream can span all five retries in one turn generation.
        # Zero means no continuation is waiting for submission.
        self.pending_native_segment = 0

        # One timer per continuous wait. Tools and receipts remain owned by
        # AgentSession and the durable delivery FIFO respectively.
        self._wait_timer: asyncio.TimerHandle | None = None
        self._wait_generation = None
        self._waiting_since = 0.0
        self._direct_waits = 0
        self.wait_receipt_seq = 0

    def owner_wait_generation(self):
        from app.restart_drain import _session_generation

        return self.s._turn_gen, self.s._turn_start_cancel_gen, _session_generation(self.s)

    @property
    def pending_tool_wait(self) -> dict | None:
        if (not self._wait_timer or self.s.status != AgentStatus.RUNNING
                or self._wait_generation != self.owner_wait_generation()):
            return None
        # This snapshot may also be read by a dashboard worker thread.
        tools = [name for key, name in self.s._tool_names_by_id.copy().items() if isinstance(key, str)]
        name = str(tools[0]) if tools else None
        if name is not None and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{0,47}", name):
            name = "tool"
        return dict(tool_name=name, tool_count=len(tools), waiting_since=self._waiting_since)

    def owner_queued(self, since: float, receipt_seq: int = 0):
        if self.s.status != AgentStatus.RUNNING or self.s._manually_interrupted:
            return None
        if self._wait_generation != self.owner_wait_generation():
            self.clear_owner_wait()
        if receipt_seq:
            self.wait_receipt_seq = receipt_seq
        else:
            self._direct_waits += 1
        if not self._wait_timer:
            self._waiting_since = since
            self._wait_generation = self.owner_wait_generation()
            self._wait_timer = asyncio.get_running_loop().call_later(
                max(0, since + TOOL_WAIT_WARNING_SECONDS - time.time()), self._warn_owner_wait,
            )
        return self._wait_timer

    def _warn_owner_wait(self):
        wait = self.pending_tool_wait
        if wait:
            tool = wait["tool_name"]
            label = f" ({tool})" if tool else ""
            self.s._log("warning", f"Сообщение ждёт отправки больше минуты{label}. "
                        "Выполнение можно остановить вручную.")

    def owner_settled(self, timer):
        if timer and timer is self._wait_timer:
            self._direct_waits -= 1
            if not self._direct_waits and not self.wait_receipt_seq:
                self.clear_owner_wait()

    def receipt_settled(self, seq, prior=None):
        if seq == self.wait_receipt_seq:
            self.wait_receipt_seq = prior or 0
            if not self._direct_waits and not self.wait_receipt_seq:
                self.clear_owner_wait()

    def clear_owner_wait(self):
        if self._wait_timer:
            self._wait_timer.cancel()
            self._wait_timer = None
        self.wait_receipt_seq = self._direct_waits = 0

    @contextmanager
    def claim_native_segment(self):
        """A Claude steer may resume a capped turn before the delayed prompt."""
        segment = self.pending_native_segment
        self.pending_native_segment = 0
        try:
            yield
        except BaseException:
            if (segment and self.s.status == AgentStatus.RUNNING
                    and self.s._auto_continue_count == segment):
                self.pending_native_segment = segment
            raise

    def cancel_auto_report(self) -> None:
        s = self.s
        if s._auto_report_task and not s._auto_report_task.done():
            s._auto_report_task.cancel()
        s._auto_report_task = None

    def track_handoff(self, delivery_id: str) -> None:
        # ACP can publish a terminal event while send() awaits submission.
        if self._handoff_failed:
            from app.message_deliveries import schedule_handoff_failure

            schedule_handoff_failure(delivery_id, "SUBMITTED")
        else:
            self._handoff_ids.add(delivery_id)

    def _fail_handoffs(self) -> None:
        if getattr(self.s, "_manually_interrupted", False) and not getattr(self.s, "_stopping", False):
            return
        from app.message_deliveries import schedule_handoff_failure

        self._handoff_failed = True
        for key in self._handoff_ids:
            schedule_handoff_failure(key, "SUBMITTED")
        self._handoff_ids.clear()

    def bump_turn_gen(self, *, continuing=False) -> None:
        """Новый ход начался. Авто-отчёт прошлого хода НЕ отменяется: это уже факт, он
        записывается и доставляется durable (`turn_signals`), новый ход его не стирает."""
        if not continuing:
            self._handoff_ids.clear()
        self._handoff_failed = False
        self.rate_retry_pending = False
        self._job_inputs = ()
        self._job_failure_handled = False
        self._reported_runtime_errors.clear()
        self.pending_native_segment = 0
        self.s._finishing_log = None
        self.s._turn_log_start = self.s._log_write_generation
        self.clear_owner_wait()
        self.s._tool_names_by_id.clear()
        self.s._turn_gen += 1
        self.s._turn_finished_event.clear()

    def new_runtime_errors(self, errors: Iterable[str]) -> list[str]:
        """Return descriptions that have not already appeared in this turn's chat."""
        descriptions = []
        for error in errors:
            detail = str(error).strip()
            if (not detail or detail.lower() in _RUNTIME_ERROR_CODES
                    or detail.startswith("[ede_diagnostic]") or detail in self._reported_runtime_errors):
                continue
            self._reported_runtime_errors.add(detail)
            descriptions.append(detail)
        return descriptions

    @property
    def has_job_input(self) -> bool:
        return bool(self._job_inputs)

    def track_job_inputs(self, inputs) -> None:
        # A root has no superior to recover its jobs. Leave its own wakes on
        # the ordinary retry path, but never retry a failure notice from a child.
        tracked = (background_turns.is_notice if self.s.is_root_orchestrator
                   else background_turns.is_job_input)
        self._job_inputs = tuple(p for p in inputs if tracked(p))

    def _handle_job_failure(self, reason: str, model_error: str = "") -> bool:
        """A wake may already have consumed its signal. Never retry its provider turn."""
        s = self.s
        if not self._job_inputs:
            return False
        if self._job_failure_handled or s._manually_interrupted or reason in {
            "interrupted", "cancelled", "canceled",
        }:
            return True
        from app.turn_signals import make_key

        self._job_failure_handled = True
        delivery = s._active_delivery_context
        for item in self._job_inputs:
            if background_turns.is_notice(item):
                s._log("warning", f"Background failure notice turn failed. notice={item.ref}")
                continue
            delivery_id = ""
            if getattr(delivery, "provenance", None) == item:
                delivery_id = getattr(delivery, "delivery_id", "")
            try:
                background_turns.escalate(s, item, delivery_id, make_key(s, s.name), model_error)
            except Exception as error:
                # A notice failure must not strand the worker in RUNNING or expose the source.
                s._log("error", f"Background failure notice unavailable ({type(error).__name__}) "
                       f"job={item.ref} delivery_id={delivery_id}")
        return True

    def begin_turn_shell_policy(
        self,
        provenance: MessageProvenance | None = None,
        *,
        owner_initiated: bool = False,
    ) -> bool:
        """Compute and propagate Hands Off Main unattended shell-policy state for this turn."""
        unattended = should_enforce_unattended_guard(
            self.s, provenance, owner_initiated=owner_initiated,
        )
        self.s._unattended_turn = unattended
        self.sync_backend_shell_policy()
        return unattended

    def sync_backend_shell_policy(self) -> None:
        """Propagate current unattended turn state to the active backend and subprocess marker."""
        from app.shell_policy import sync_unattended_state_file

        unattended = bool(getattr(self.s, "_unattended_turn", False))
        backend = getattr(self.s, "_backend", None)
        if backend is None:
            return
        try:
            backend._unattended_turn = unattended
        except Exception:
            pass
        state_file = getattr(backend, "unattended_state_file", None)
        if state_file:
            sync_unattended_state_file(state_file, unattended)

    def end_turn_shell_policy(self) -> None:
        """Clear unattended turn shell-policy state when a turn ends."""
        self.s._unattended_turn = False
        self.sync_backend_shell_policy()

    def evaluate_shell_policy(self, command: str) -> str | None:
        """Evaluate shell policy for a command under this session's current turn guard mode."""
        from app.shell_policy import classify_shell_command

        return classify_shell_command(
            command,
            unattended=bool(getattr(self.s, "_unattended_turn", False)),
        )

    def unattended_context(self):
        """Return a context manager binding shell_policy's ContextVar to this session's turn mode."""
        from app.shell_policy import unattended_shell_policy

        return unattended_shell_policy(bool(getattr(self.s, "_unattended_turn", False)))

    def publish_turn_finished(self) -> None:
        self.clear_owner_wait()
        self.s._tool_names_by_id.clear()
        self.pending_native_segment = 0
        self.end_turn_shell_policy()
        self.s._turn_finished_event.set()
        from app.restart_drain import notify_drain_settled

        notify_drain_settled()

    def track_parent_report(self, event: AgentEvent, tool_name: str) -> None:
        """Only a successful send to this worker's parent suppresses its auto-report.

        All runtimes supply the complete tool arguments in `tool_use` content. A
        failed MCP call may still arrive as a normal text result (older harnesses).
        Unknown/missing arguments cannot establish that the parent was told.
        """
        s = self.s
        call_id = str(event.metadata.get("tool_use_id") or "")
        if not call_id:
            return
        from app.acp_tools import canonical_orchestra_tool_name
        raw_name = tool_name
        parsed_args = None
        if event.type in {"tool_use", "tool_update"}:
            raw_in = event.metadata.get("raw_input")
            if isinstance(raw_in, dict):
                parsed_args = raw_in
            else:
                arg_text = event.content.split(": ", 1)[1] if ": " in event.content else event.content.partition(":")[2]
                try:
                    parsed_args = json.loads(arg_text)
                except (TypeError, ValueError):
                    parsed_args = None
            if raw_name in {"use_tool", "call_mcp_tool"} and isinstance(parsed_args, dict):
                inner_name = parsed_args.get("tool_name") or parsed_args.get("ToolName") or ""
                if inner_name:
                    raw_name = str(inner_name)
                    parsed_args = parsed_args.get("tool_input") or parsed_args.get("Arguments") or parsed_args
        canonical_tool = canonical_orchestra_tool_name(raw_name)
        if event.type in {"tool_use", "tool_update"} and canonical_tool == "mcp__orchestra__send_message":
            if not isinstance(parsed_args, dict):
                return
            target = parsed_args.get("to")
            parent = s.parent_name or s.parent_id or s.last_task_sender
            if target and target in {parent, s.parent_id}:
                s._report_calls[call_id] = s._turn_gen
        elif event.type == "tool_result":
            generation = s._report_calls.pop(call_id, None)
            if generation is None or generation != s._turn_gen or event.metadata.get("is_error"):
                return
            if canonical_tool is not None and canonical_tool != "mcp__orchestra__send_message":
                return
            result = event.content.strip()
            try:
                receipt = json.loads(result)
            except (TypeError, ValueError):
                receipt = None
            if isinstance(receipt, dict):
                from app.message_deliveries import report_receipt_accepted

                accepted = report_receipt_accepted(receipt)
            else:
                accepted = result.startswith((
                    "Message sent", "Message accepted", "Message was submitted",
                    "Message is waiting for the target's next turn",
                    "Message delivery is deferred by a quota gate",
                ))
            if not accepted:
                return
            s._did_report = True

    def fire_auto_report(self, *, include_owner_initiated: bool = False) -> None:
        """Send auto-report to parent immediately when worker goes idle.
        Root orchestrators and sub-orchestrators do not auto-report on normal
        turn end — they report explicitly via send_message (sub-orchestrators
        still surface failed/abnormal turns so parent hears about crashes).
        Workers that finish without calling send_message rely on this report
        to notify their parent.
        """
        s = self.s

        def skipped(reason: str) -> None:
            s._log("status", f"auto-report skipped: {reason}")

        if getattr(s, "is_root_orchestrator", False) or not s.on_idle:
            return
        if "workflow_run" in getattr(s, "disabled_tools", ()):
            from app.db import kv_get
            from app.workflow_runs import active
            if run_id := kv_get(f"workflow_child:{s.id}"):
                try:
                    active(run_id)
                except (KeyError, OSError, ValueError):
                    pass
                else:
                    return
        if (getattr(s, "is_orchestrator", False) or getattr(s, "role", "") == "sub-orchestrator") and s._last_turn_ok:
            return
        if s._manually_interrupted:
            skipped("manual interrupt")
            return
        # A journal interruption has no automatic continuation to report
        # later. Preserve queued input and report the failed turn now.
        journal_failed = (
            include_owner_initiated and getattr(s, "status", None) == AgentStatus.INTERRUPTED
            and s._journal_interrupted_gen == s._turn_gen
        )
        if (s._pending_messages or s._compacting) and not journal_failed:
            skipped("pending messages" if s._pending_messages else "compacting")
            return
        if s._last_turn_ok and not s._turn_logs:
            skipped("successful turn without output")
            return
        # An unparented worker started directly from dashboard/TG has nobody to report
        # to. A parented child must still report: parent_name survives service restarts
        # even when the transient last_task_sender metadata does not.
        if not s.last_task_sender and not (s.parent_name or s.parent_id):
            skipped("no parent")
            return
        # #219 T1b: автоотчёт идёт мимо роута `send_message`, поэтому
        # завершение хода участника нужно зарегистрировать в барьере здесь.
        from app import fan_barrier
        # #276: вопрос/статус тоже ставит `_did_report`, но это не завершение.
        # Конец хода — единственный сигнал по такому ребёнку; ранний return
        # по `_did_report` оставлял его pending навсегда.
        if fan_barrier.should_buffer(s.name):
            # #231: осушение проверяется В ТОЙ ЖЕ транзакции, что и фиксация терминала.
            # Раздельные «посмотреть» и «записать» пропускают `wake=False`, легший
            # между ними, — и веер отпустится по ребёнку, не видевшему своего входа.
            final_text = getattr(s, "_last_text_output", None)
            if fan_barrier.record_terminal(
                s.name,
                "done" if s._last_turn_ok else "failed",
                summary=final_text if isinstance(final_text, str) else None,
                # Only a final journal failure can settle with unread input.
                # It records "failed" and leaves every mailbox row untouched.
                require_drained_scope=None if journal_failed else s.scope,
            ):
                fan_id = fan_barrier.fan_id_for_child(s.name, include_released=True)
                target = fan_barrier.parent_of(fan_id) if fan_id else None
                if target:
                    # #231 T6: адресат тот же, что и на явном пути. Иначе поведение
                    # зависело бы от того, позвал ребёнок `send_message` или промолчал,
                    # и молчаливый ребёнок будил бы дорогого родителя мимо редьюсера.
                    reducer = fan_barrier.reducer_of(fan_id)
                    recipient = reducer or target[0]

                    async def _deliver_manifest(name=recipient, scope=target[1],
                                                fid=fan_id):
                        from app.deps import manager
                        dest = await manager.ensure_loaded(name, scope)
                        if dest:
                            provenance = MessageProvenance(
                                origin="platform", senders=("Orchestra",),
                                subtype="fan_manifest", ref=str(fid or ""),
                            )
                            await manager.send(
                                dest.id, fan_barrier.manifest_text(fid),
                                provenance=provenance,
                            )
                    s._auto_report_task = asyncio.create_task(_deliver_manifest())
            return

        if (
            getattr(s, "_owner_initiated_turn", False)
            and not include_owner_initiated
        ):
            skipped("owner initiated turn")
            return
        if s._did_report:
            skipped("explicit report to parent")
            return

        last_texts = s._turn_logs[-5:] if s._turn_logs else []
        stop_reason = s._last_stop_reason
        turn_ok = s._last_turn_ok

        async def _do_report():
            try:
                await s.on_idle(
                    s.name,
                    s.scope,
                    last_texts,
                    stop_reason,
                    turn_ok,
                )
            except Exception as e:
                logger.error(f"Auto-report failed for {s.name}: {e}")

        s._auto_report_task = asyncio.create_task(_do_report())

    def report_abnormal_end(self, reason: str) -> None:
        """Ход закончился не событием turn_end (умер слушатель, оборван поток): родитель
        всё равно должен узнать, как и после обычного неуспешного хода."""
        s = self.s
        self._cache_bust = CacheBustDetector()
        s._last_turn_ok = False
        s._last_stop_reason = reason
        self._fail_handoffs()
        if not self._handle_job_failure(reason):
            self.fire_auto_report(include_owner_initiated=True)

    def _observe_prefix_cache(self, event: AgentEvent) -> None:
        from app.backend_antigravity import ANTIGRAVITY_CACHE_TTL_SEC

        s = self.s
        meta = event.metadata
        input_tokens, cached = self._cache_bust.request_counts(s.backend_type, meta)
        end = time.monotonic()
        result = self._cache_bust.observe(
            runtime=s.backend_type,
            model=s.model,
            start=s._turn_start or end,
            end=end,
            input_tokens=input_tokens,
            cache_read=cached,
            ttl=ANTIGRAVITY_CACHE_TTL_SEC if s.backend_type == "antigravity" else 300,
            prefix_changes=meta.get("prefix_cache_changes") or (),
        )
        if result:
            payload = json.dumps(result, ensure_ascii=False)
            logger.warning("[%s] cache_bust_detected %s", s.name, payload)
            s._log("cache_bust_detected", payload)

    async def write_turn_mailbox(self, operation, /, *args, **kwargs):
        """Keep turn-end cleanup behind already-started holds and steer acknowledgements."""
        async with self._turn_mailbox_lock:
            return await run_write(operation, *args, **kwargs)

    async def settle_turn_mailbox(self, event: AgentEvent) -> None:
        """Settle native steer backups before publishing idle or claiming the next batch."""
        self.clear_owner_wait()
        event_id = str(event.metadata.get("event_id") or "")
        if not event_id:
            return
        if not event.metadata.get("ok", True):
            await self.recover_failed_turn_steers(event_id)
        elif self.s.backend_type == "codex":
            from app import mailbox

            try:
                await self.write_turn_mailbox(mailbox.complete_codex_steers, self.s.name, self.s.scope, event_id)
            except Exception as error:
                logger.warning(
                    f"[{self.s.name}] successful-turn steer cleanup failed: "
                    f"{type(error).__name__}: {error}"
                )

    def handle_turn_end(self, event: AgentEvent) -> None:
        from app.live_broker import broker

        s = self.s
        self.clear_owner_wait()
        s._cancel_checklist_reminder()
        meta = event.metadata
        request_too_large = is_request_too_large(event)
        self._observe_prefix_cache(event)
        invocation_id = getattr(s, "_skillcache_invocation_id", None)
        lineage = {}
        if invocation_id:
            lineage = {
                "invocation_id": invocation_id,
                "invocation_events": s._skillcache_seq,
                "invocation_exclusion": s._skillcache_exclusion,
            }
            s._skillcache_invocation_id = None
        cost_unaccounted = (
            meta.get("cost_unaccounted") is True
            or ("cost_usd" in meta and meta.get("cost_usd") is None)
        )
        billing_mode = str(meta.get("billing_mode") or "subscription")
        est_usage = meta.get("estimated_usage")
        use_estimate = (
            cost_unaccounted
            and isinstance(est_usage, dict)
            and meta.get("stop_reason") != "antigravity_cooldown"
        )
        turn_meta = meta
        usage = event.usage
        reported_payload = meta.get("normalized_usage")
        normalized_payload = reported_payload
        if meta.get("usage_scope") in ("session", "interval"):
            # A cumulative ACP report after an unmetered step spans prompts.
            # Keep its raw measurement, but only persist attributable turn data.
            usage = None
            turn_meta = {**meta, "input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_create": 0}
        if use_estimate:
            estimate = AggregateUsage.normalized(
                input_tokens=est_usage.get("input_tokens"),
                output_tokens=est_usage.get("output_tokens", 0),
                cache_read_tokens=est_usage.get("cache_read_tokens"),
                cache_create_tokens=est_usage.get("cache_create_tokens", 0),
                accuracy="estimated",
            )
            normalized_payload = {**estimate.derived(), **(est_usage.get("normalized") or {})}
            turn_meta = {
                **meta,
                "cost_usd": est_usage.get("cost_usd"),
                "cost_usd_cached": 0.0,
                "cost_is_delta": True,
                "cost_unaccounted": False,
                "input_tokens": estimate.input_tokens,
                "output_tokens": estimate.output_tokens,
                "cache_read": estimate.cache_read_tokens,
                "cache_create": estimate.cache_create_tokens,
                "cache_hit": None,
                "normalized_usage": normalized_payload,
            }
            # The typed provider aggregate may be incomplete. Keep its current context below.
            usage = None
            cost_unaccounted = turn_meta["cost_usd"] is None
        if request_too_large and s._compacting and "session_id" in turn_meta:
            # A rejected compact acknowledgement cannot adopt its candidate context.
            turn_meta = {**turn_meta, "session_id": None}
        aggregate = usage.aggregate if usage is not None else None
        api_equivalent = None
        if billing_mode == "free":
            cost_unaccounted = False
            api_equivalent = meta.get("api_equivalent_usd")
            if api_equivalent is None and isinstance(reported_payload, dict):
                api_equivalent = reported_payload.get("api_equivalent_usd")
            if api_equivalent is None and normalized_payload is not None:
                api_equivalent = normalized_payload.get("api_equivalent_usd")
            if api_equivalent is None and use_estimate:
                api_equivalent = est_usage.get("api_equivalent_usd")
                if api_equivalent is None:
                    api_equivalent = est_usage.get("cost_usd")
            if api_equivalent is not None:
                if normalized_payload is None:
                    normalized_payload = (aggregate or usage_for_runtime(
                        s.backend_type,
                        input_tokens=turn_meta.get("input_tokens", 0),
                        output_tokens=turn_meta.get("output_tokens", 0),
                        cache_read_tokens=turn_meta.get("cache_read", 0),
                        cache_create_tokens=turn_meta.get("cache_create", 0),
                    )).derived()
                normalized_payload = {**normalized_payload, "api_equivalent_usd": api_equivalent}
        s._turn_start = 0
        ok, sr, nt = s._cost.apply_turn_result(turn_meta, usage, estimated=use_estimate)
        if request_too_large:
            s._turn_logs.append(s._record_request_too_large())
        elif ok and not s._compacting:
            s._request_too_large = False
        if billing_mode != "free" and turn_meta.get("cost_unaccounted"):
            cost_unaccounted = True
        if ok and sr == "end_turn" and s.backend_type == "antigravity" and meta.get("profile_epoch"):
            from app.routes.system import _refresh_antigravity_usage

            asyncio.create_task(_refresh_antigravity_usage(), name="antigravity-quota-after-turn")
        event_id = str(meta.get("event_id") or "")
        try:
            quota_snapshot = _cached_quota_snapshot(s.backend_type, s.model)
        except Exception as error:
            logger.warning(
                f"[{s.name}] quota cache read failed: "
                f"{type(error).__name__}: {error}"
            )
            quota_snapshot = _unknown_quota_snapshot()
        reservation = getattr(s, "_active_shadow_reservation", None)
        if event_id and reservation is not None:
            s._shadow_settle(
                reservation,
                event_id,
                str(meta.get("ended_at") or datetime.now(timezone.utc).isoformat()),
                actual={
                    "ok": ok,
                    "stop_reason": sr,
                    "terminal_quota": quota_snapshot["state"],
                },
            )
        if event_id:
            baseline_fields = {}
            if (billing_mode != "free" and not use_estimate
                    and not meta.get("cost_is_delta") and turn_meta.get("session_id")):
                baseline_fields = {
                    "native_session_id": str(turn_meta["session_id"]),
                    "provider_cost_usd": (
                        s._last_cost if meta.get("provider_cost_cumulative") and meta.get("cost_usd") is not None
                        else meta.get("cost_usd")
                    ),
                }
            if nt and event_id.startswith("rt:runner:") and s._cost.direct_relay_turns:
                baseline_fields["session_totals"] = (
                    s.total_turns, s.total_input_tokens, s.total_output_tokens,
                    s.total_cache_read_tokens, s.total_cache_create_tokens,
                )
            s._submit_db_write(
                turn_usage_add,
                **lineage,
                event_id=event_id,
                session_id=s.id,
                scope=s.scope,
                task_id=s.task_id,
                runtime=s.backend_type,
                model=s.model,
                billing_mode=billing_mode,
                codex_speed=meta.get("codex_speed"),
                ok=ok,
                stop_reason=sr,
                cost_usd=None if cost_unaccounted else s._turn_cost,
                cost_unaccounted=cost_unaccounted,
                input_tokens=aggregate.input_tokens if aggregate else turn_meta.get("input_tokens", 0),
                output_tokens=aggregate.output_tokens if aggregate else turn_meta.get("output_tokens", 0),
                cache_read_tokens=aggregate.cache_read_tokens if aggregate else turn_meta.get("cache_read", 0),
                cache_create_tokens=aggregate.cache_create_tokens if aggregate else turn_meta.get("cache_create", 0),
                turn_duration_ms=meta.get("turn_duration_ms"),
                api_duration_ms=meta.get("api_duration_ms"),
                reasoning_tokens=meta.get("reasoning_tokens"),
                duration_basis=meta.get("duration_basis"),
                provider_api_duration_ms=meta.get("provider_api_duration_ms"),
                model_estimate_duration_ms=meta.get("model_estimate_duration_ms"),
                tool_duration_sum_ms=meta.get("tool_duration_sum_ms"),
                tool_union_duration_ms=meta.get("tool_union_duration_ms"),
                tool_intervals_count=meta.get("tool_intervals_count"),
                tool_intervals_missing=meta.get("tool_intervals_missing"),
                provider_source_records=meta.get("provider_source_records"),
                normalized_usage=normalized_payload,
                **baseline_fields,
                **quota_snapshot["state"],
            )
        context_known, context_reason = False, None
        if not (request_too_large and s._compacting):
            context_known, context_reason = s._cost.update_context_from_turn(turn_meta, event.usage)
        if context_reason:
            s._log(
                "status",
                f"context unknown ({context_reason}); automatic compaction skipped",
            )
        if not context_known and not request_too_large:
            s._cancel_precompact_timer("context_unknown")
        subscription_limited = s._session_limit_hit
        # A failed segment is recoverable only on positive SDK evidence.
        # Other runtimes retain their successful native-limit contract.
        if sr in ("error_max_turns", "max_turns") and ok:
            turn_limit = meta.get("claude_turn_limit", True)
        else:
            turn_limit = (
                s.backend_type == "claude" and meta.get("claude_turn_limit") is True
                and sr in ("error_max_turns", "max_turns")
            )
        can_continue = (
            turn_limit and not subscription_limited and not s._manually_interrupted
            and s.status == AgentStatus.RUNNING
        )
        will_auto_continue = can_continue and s._auto_continue_count < s.AUTO_CONTINUE_MAX
        allow_context_compaction = (
            not subscription_limited and not will_auto_continue and not s._request_too_large
        )
        # Deferred context (Claude) still holds the PREVIOUS turn's number;
        # only the fresh API reading may schedule compaction for this turn.
        context_deferred = bool(meta.get("context_deferred")) or isinstance(
            getattr(event.usage, "current", None), DeferredContext)
        if not request_too_large:
            s._spawn_bg(
                s._refresh_context_from_api(
                    schedule_compaction_on_success=(
                        allow_context_compaction
                        and (not context_known or context_deferred)
                    ),
                ),
            )

        model_error = str(meta.get("model_error") or "")
        failure_detail = ""
        if not ok and not will_auto_continue and not request_too_large:
            if sr in ("interrupt", "interrupted", "cancelled", "canceled"):
                s._log("status", f"turn interrupted ({sr})")
            elif (sr in ("protocol", "protocol_error", "reader_failure")
                  or model_error in ("protocol", "protocol_error", "reader_failure")
                  or meta.get("reader_failure")):
                failure_detail = "the runtime could not read or interpret its event stream."
            elif isinstance(sr, str) and (sr == "process_exit" or sr.startswith("process_exit_")):
                failure_detail = "the runtime process exited before completing the turn."
            elif errors := self.new_runtime_errors(meta.get("errors") or ()):
                s._log("error", f"turn FAILED: {'; '.join(errors)}")
                s._turn_error_gen = s._turn_gen
            elif not subscription_limited:
                failure_detail = {
                    "server_error": "the model service reported a server error.",
                    "rate_limit": "the model service reached a rate limit.",
                    "provider_error": "the model provider reported an error.",
                    "hub_error": "the remote runtime failed.",
                }.get(model_error or sr, "the runtime reported failure without an explanation.")
        fallback_reported = bool(
            failure_detail and s._log_unexpected_turn_end(failure_detail, event_id=event_id)
        )

        if can_continue:
            from app.restart_drain import is_draining, park_execution

            if self.pending_native_segment:
                return
            if s._auto_continue_count >= s.AUTO_CONTINUE_MAX:
                logger.warning(f"[{s.name}] auto-continue cap ({s.AUTO_CONTINUE_MAX}) reached — staying idle")
                s._log("error", f"auto-continue cap reached ({s.AUTO_CONTINUE_MAX}) — agent stuck at {sr}")
            elif is_draining():
                continue_idx = s._auto_continue_count + 1
                expected_gen = s._turn_gen
                s._auto_continue_count = 0
                s._log("status", f"{sr} ({nt} turns) during drain — parking auto-continue durably")

                def finish_parked():
                    broker.clear_live(s.id)
                    self.finish_turn_status()

                s._after_journal(finish_parked)
                provenance = MessageProvenance(
                    origin="system", senders=("system",), subtype="turn_limit_continue",
                )

                async def _park_continue() -> None:
                    try:
                        await park_execution(
                            s,
                            "[system] Turn limit reached. Continue where you left off.",
                            provenance=provenance,
                            chat_logged=False,
                            origin_key=f"auto_continue:{s.id}:{expected_gen}:{continue_idx}",
                        )
                    except Exception as park_error:
                        logger.warning(f"[{s.name}] drain park of auto-continue failed: {park_error}")

                s._spawn_bg(_park_continue())
                return
            else:
                s._auto_continue_count += 1
                self.pending_native_segment = s._auto_continue_count
                s._log("status", f"{sr} ({nt} turns), auto-continuing "
                                 f"({s._auto_continue_count}/{s.AUTO_CONTINUE_MAX})")
                s._after_journal(lambda: broker.clear_live(s.id))
                s._spawn_bg(s._auto_continue(s._turn_gen, native_segment=self.pending_native_segment))
                return
        else:
            s._auto_continue_count = 0

        _kesha_summary = str(meta.get("assistant_text") or getattr(s, "_last_text_output", "") or "")
        server_error_retry = None
        job_failure = not ok and self._handle_job_failure(sr, model_error)
        if (not ok and not job_failure and not request_too_large
                and model_error == "server_error" and not subscription_limited):
            if s._server_error_retries < s.SERVER_ERROR_MAX_RETRIES:
                s._server_error_retries += 1
                delay = s.SERVER_ERROR_RETRY_DELAY * s._server_error_retries
                server_error_retry = (delay, s._turn_gen)
                s._log(
                    "status",
                    f"transient server_error — fresh-backend retry in {delay}s "
                    f"({s._server_error_retries}/{s.SERVER_ERROR_MAX_RETRIES})",
                )
            else:
                s._log(
                    "status" if fallback_reported else "error",
                    f"server_error — gave up after {s.SERVER_ERROR_MAX_RETRIES} retries",
                )

        live_pct = s._last_context.get("percentage", 0)
        ctx_s = f"ctx:{live_pct}%" if live_pct else ""
        def _fc(v):
            return f"{v:.4f}" if v < 0.01 and v > 0 else f"{v:.2f}"
        if billing_mode == "free":
            cost_summary = _free_turn_cost_summary(api_equivalent)
        elif cost_unaccounted and s.backend_type == "antigravity":
            cost_summary = "стоимость хода недоступна: ACP не подтвердил дельту"
        elif cost_unaccounted:
            cost_summary = f"cost unaccounted for {s.model}"
        else:
            cost_summary = (
                f"${_fc(s._turn_cost)} turn, ${_fc(s._context_cost)} ctx, "
                f"${_fc(s._session_cost)} session, ${_fc(s.cost_usd)} total"
            )
        if meta.get("codex_speed") == "fast":
            cost_summary = f"Codex Fast · {cost_summary} (API estimate)"
        if meta.get("price_may_be_understated") is True:
            cost_summary += (
                f" {PRICE_MAY_BE_UNDERSTATED_MARKER}"
                " (цена API-эквивалента может быть занижена)"
            )
        measurements = ""
        if s.backend_type == "hub":
            measurements = (
                f"; prompt_chars={meta.get('prompt_chars', 0)}"
                f" response_chars={meta.get('response_chars', 0)}"
                f" sync_changed_files={meta.get('sync_changed_files', 0)}"
                f" duration_ms={meta.get('turn_duration_ms')}"
            )
        # Only the ordered journal consumes this flag. A synchronous log
        # adapter can forward **kwargs straight to db.add_log.
        terminal_kw = {"terminal": True} if "terminal" in inspect.signature(s._log).parameters else {}
        s._log(
            "status",
            f"turn ended ({sr}, {nt} turns, {cost_summary} {ctx_s}){measurements}",
            event_id=event_id,
            **terminal_kw,
        )
        # This internal signal identifies the matching provider ACK. The compact
        # reader waits for its journal commit before adopting the new session.
        if s._compact_ack_event is not None and s._turn_gen == s._compact_ack_gen:
            s._compact_ack_event.set()

        def finish():
            if ok:
                self._handoff_ids.clear()
            elif server_error_retry is None and not self.rate_retry_pending:
                self._fail_handoffs()
            broker.clear_live(s.id)
            s._spawn_bg(_push_kesha_inbox_if_subscribed(
                s.id, s.name, s.scope, ok=ok, stop_reason=sr, summary_text=_kesha_summary,
            ))
            self.finish_turn_status()
            self.after_turn_idle_actions(
                live_pct,
                allow_auto_report=server_error_retry is None and not job_failure,
                allow_precompact=(
                    allow_context_compaction and context_known and not context_deferred
                ),
                subscription_limited=subscription_limited,
            )
            if server_error_retry is not None:
                s._spawn_bg(s._retry_after_server_error(*server_error_retry))

        s._after_journal(finish)

    async def recover_failed_turn_steers(self, turn_id: str) -> int:
        """Requeue steers of a turn that ended without success; idempotent.

        A failure before the recovery intent is durable retries in-process; one
        after it is finished by the delivery sweeper.
        """
        from app import message_deliveries

        s = self.s
        try:
            recovered = await self.write_turn_mailbox(message_deliveries.requeue_failed_turn, s.id, turn_id)
        except Exception as error:
            logger.warning(
                f"[{s.name}] failed-turn steer recovery unavailable, retrying: "
                f"{type(error).__name__}: {error}"
            )
            s._spawn_bg(self._retry_steer_recovery(turn_id))
            return 0
        if recovered:
            s._log("status", f"steered messages waiting for next turn: {recovered}")
        return recovered

    async def _retry_steer_recovery(self, turn_id: str) -> None:
        from app import message_deliveries

        s = self.s
        for delay in STEER_RECOVERY_RETRY_DELAYS:
            await asyncio.sleep(delay)
            try:
                recovered = await run_write(
                    message_deliveries.requeue_failed_turn, s.id, turn_id,
                )
            except Exception as error:
                logger.warning(
                    f"[{s.name}] failed-turn steer recovery retry failed: "
                    f"{type(error).__name__}: {error}"
                )
                continue
            if recovered:
                s._log("status", f"steered messages waiting for next turn: {recovered}")
                wake = getattr(s, "_wake_durable_message_deliveries", None)
                if callable(wake):
                    wake()
            return
        s._log("error", "steered messages of the failed turn could not be requeued")

    def finish_turn_status(self) -> None:
        """Set IDLE or WAITING based on bg jobs, then persist."""
        s = self.s
        s._cancel_checklist_reminder()
        from app.bg_jobs import bg_manager
        if bg_manager and bg_manager.has_active_jobs(s.id):
            s.status = AgentStatus.WAITING
            s._log("status", "waiting for bg jobs")
        else:
            s.status = AgentStatus.IDLE
            s.progress_pct = 0
            s.progress_status = ""
        s._persist()
        self.publish_turn_finished()

    def after_turn_idle_actions(
            self, live_pct: int, *, allow_auto_report: bool = True,
            allow_precompact: bool = True,
            subscription_limited: bool = False) -> None:
        """Post-turn actions: compact ack, scope idle, auto-compact, auto-report, flush/hibernate."""
        s = self.s

        # finish_turn_status() has already set IDLE/WAITING and persisted, so waking
        # here can never resume an agent mid-turn.
        if subscription_limited:
            from app.limit_wake import schedule_wake_auto

            s._spawn_bg(schedule_wake_auto())
        if allow_precompact:
            self.schedule_context_compaction(live_pct)
        s._spawn_bg(s._notify_scope_idle())

        # #231 T3: накопленное в ящике выдаётся в КОНЦЕ уже оплаченного хода, поэтому
        # активация за него не платится второй раз (пробуждение стоит ~$0.15 плюс весь
        # развёрнутый ход — .orchestra/tasks/231/research.md §3.1).
        # Идёт СТРОГО ДО `fire_auto_report`: под включённым барьером авто-отчёт фиксирует
        # терминальное состояние ребёнка и может отпустить веер, пока у этого же ребёнка
        # лежит невыданный вход, — родитель получит сводку по недоработавшему ребёнку.
        from app import mailbox
        from app.restart_drain import is_draining

        if is_draining():
            self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
            return
        if self.hold_mailbox_after_stop():
            self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
            return
        try:
            queued = mailbox.claimable_count(s.name, s.scope)
        except Exception as exc:
            # Ящик — побочная услуга, жизненный цикл хода важнее. Недоступная таблица
            # (не мигрированная БД, урезанный тестовый стенд) не имеет права ронять
            # завершение хода У ВСЕХ агентов: громко в журнал и обычным путём дальше.
            from app.errtext import err_text as _err
            s._log("error", f"mailbox недоступен, ход завершается обычным путём: {_err(exc)}")
            queued = 0
        if queued:
            s._log("status", f"mailbox: {queued} — продолжаю ход вместо пробуждения")
            s._spawn_bg(self._deliver_mailbox(
                None, live_pct,
                allow_auto_report=allow_auto_report,
            ))
            return

        self._idle_tail(live_pct, allow_auto_report=allow_auto_report)

    def _holds_mailbox_on_manual_stop(self) -> bool:
        s = self.s
        runtime = getattr(s, "backend_type", "")
        return runtime in {"codex", "antigravity"} or (runtime == "claude" and s.is_orchestrator)

    def hold_mailbox_after_stop(self) -> bool:
        """Do not restart a turn solely to replay held messages after the owner's Stop.

        Codex folds the rows into the next input; other orchestrators wait for that
        turn to finish, then recheck the original senders before replaying.
        """
        s = self.s
        if not self._holds_mailbox_on_manual_stop() or not getattr(s, "_manually_interrupted", False):
            return False
        from app import mailbox

        s._mailbox_held_after_stop = True
        try:
            held = len(mailbox.pending(s.name, s.scope))
        except Exception as exc:
            from app.errtext import err_text as _err
            s._log("error", f"mailbox недоступен после остановки: {_err(exc)}")
            return True
        if held:
            s._log(
                "status",
                f"mailbox: {held} held after Stop — delivered with the next turn, "
                "not replayed now",
            )
        return True

    def mailbox_held_by_stop(self) -> bool:
        """Pure check for automatic claimants (defer waiter, delivery sweeper): after the
        owner's Stop only a turn that a new message or wake starts may take the mailbox."""
        s = self.s
        return self._holds_mailbox_on_manual_stop() and (
            getattr(s, "_manually_interrupted", False) is True
            or getattr(s, "_mailbox_held_after_stop", False) is True
        )

    async def claim_mailbox_held_after_stop(self) -> list[dict]:
        """Claim the rows held by Stop for the turn that is starting now; [] otherwise."""
        s = self.s
        if (not getattr(s, "_mailbox_held_after_stop", False)
                or getattr(s, "backend_type", "") != "codex"):
            return []
        from app import mailbox

        s._mailbox_held_after_stop = False
        try:
            return await mailbox.claim_async(s.name, s.scope)
        except asyncio.CancelledError:
            s._mailbox_held_after_stop = True
            raise
        except Exception as exc:
            from app.errtext import err_text as _err
            s._mailbox_held_after_stop = True
            s._log("error", f"mailbox: rows held after Stop stay queued: {_err(exc)}")
            return []

    async def release_mailbox_held_after_stop(self, held: list[dict]) -> None:
        """The starting turn was not submitted: the rows wait for the next one."""
        if not held:
            return
        from app import mailbox

        await run_write(mailbox.release_claim, [m["id"] for m in held])
        self.s._mailbox_held_after_stop = True

    async def complete_mailbox_held_after_stop(self, held: list[dict], backend) -> None:
        """The starting turn was submitted: acknowledge the held rows it carried."""
        if not held:
            if self.s.backend_type in TURN_END_HOLD_STRICT_RUNTIMES and not self.s._manually_interrupted:
                self.s._mailbox_held_after_stop = False
            return
        started_turn = getattr(backend, "active_turn_id", None)
        await self.complete_mailbox(held, (
            "turn", started_turn if isinstance(started_turn, str) and started_turn
            else None, False,
        ))

    def mailbox_turn_text(self, held: list[dict], message: str, *,
                          message_is_owner: bool = False) -> str:
        """Prefix the starting turn's text with the held rows: the owner's first, then
        the rest, each in arrival order; the new message is the newest of its group."""
        s = self.s
        fresh = [
            m for m in held
            if m["provenance"].subtype not in _CHAT_SHOWN_RECOVERY_SUBTYPES
        ]
        repeated = len(held) - len(fresh)
        if fresh:
            s._log("user_message", _render_mailbox(_owner_first(fresh)),
                   provenance=_mailbox_provenance(held))
        s._log(
            "status",
            f"mailbox: delivering {len(held)} message(s) held since Stop with this turn"
            + (f"; {repeated} from the stopped turn are shown above" if repeated else ""),
        )
        ordered = _owner_first(held)
        owners = sum(1 for m in held if _is_owner_row(m))
        parts = [_render_mailbox(ordered[:owners])] if owners else []
        if message_is_owner:
            parts.append(message)
        if ordered[owners:]:
            parts.append(_render_mailbox(ordered[owners:]))
        if not message_is_owner:
            parts.append(message)
        return "\n\n".join(parts)

    async def complete_mailbox(self, queued: list[dict], route=None) -> None:
        """Acknowledge exactly the rows that were submitted to the provider."""
        from app import mailbox

        s = self.s
        ids = [m["id"] for m in queued]
        recovered_delivery_ids = [
            m["provenance"].ref
            for m in queued
            if m["provenance"].subtype == "direct_message_recovery"
            and m["provenance"].ref
        ]
        if recovered_delivery_ids:
            from app import message_deliveries

            generation = getattr(s, "_turn_gen", None)
            handoffs = await self.write_turn_mailbox(
                message_deliveries.complete_recovered_mailbox_delivery,
                ids, recovered_delivery_ids, route=route,
            )
            if generation == getattr(s, "_turn_gen", None):
                for key in handoffs:
                    self.track_handoff(key)
            wake = getattr(s, "_wake_durable_message_deliveries", None)
            if callable(wake):
                wake()
        else:
            await run_write(mailbox.mark_delivered, ids)

    def turn_end_hold(self, provenance: MessageProvenance, *,
                      message_kind: str | None = None) -> tuple[str | None, str]:
        """Where a running turn takes this input (02.11): (None, "") steers it as before;
        ("hold", "") keeps it for the turn end; ("flush", reason) steers the held block
        first, then this message. Background work stays queued during a flush."""
        s = self.s
        from app import fan_barrier

        if s.backend_type == "antigravity" and (
            provenance.origin == "background_task" or (
                provenance.origin == "platform" and provenance.subtype in ACP_PLATFORM_TURN_END_HOLD
            )
        ):
            return "hold", ""
        if provenance.origin == "user":
            if s.is_orchestrator and s.backend_type in {"antigravity", "codex"}:
                return _steer_with_held_messages(s, "user steer")
            return None, ""
        if provenance.origin == "agent" and fan_barrier.is_urgent_kind(message_kind):
            return _steer_with_held_messages(s, f"urgent steer ({message_kind})")
        if not s.is_orchestrator or provenance.origin not in TURN_END_HOLD_ORIGINS:
            return None, ""
        if s.backend_type not in TURN_END_HOLD_STRICT_RUNTIMES and s.backend_type != "codex":
            return None, ""
        if _is_superior_orchestrator_sender(s, provenance):
            return _steer_with_held_messages(s, "parent steer")
        if s.backend_type in TURN_END_HOLD_STRICT_RUNTIMES:
            blocker = provenance.origin == "agent" and fan_barrier.is_blocker_kind(message_kind)
            return (None, "") if blocker else ("hold", "")
        from app import mailbox

        if provenance.origin == "background_task":
            return "hold", ""  # Cron completion never extends a running orchestrator turn.
        if fan_barrier.is_blocker_kind(message_kind):
            return "flush", f"worker escalation ({message_kind})"
        started = getattr(s, "_turn_start", 0) or 0
        if started and asyncio.get_event_loop().time() - started >= TURN_END_HOLD_MAX_TURN_SECONDS:
            return "flush", f"turn older than {TURN_END_HOLD_MAX_TURN_SECONDS // 60} min"
        try:
            waiting = mailbox.count_turn_end_holds(s.name, s.scope)
        except Exception as error:
            logger.warning(f"[{s.name}] turn-end hold unavailable, steering: {error}")
            return None, ""
        if waiting >= TURN_END_HOLD_MAX_WAITING:
            return "flush", f"{waiting + 1} messages waiting"
        return "hold", ""

    def note_turn_end_hold(self, provenance: MessageProvenance) -> None:
        """Say why the message waits and make sure the turn's age escape fires."""
        s = self.s
        try:
            from app import mailbox

            waiting = mailbox.count_turn_end_holds(s.name, s.scope)
        except Exception:
            waiting = 0
        s._log(
            "status",
            f"message held for the turn end ({provenance.origin}; {waiting} waiting)",
        )
        if s.backend_type == "codex" and getattr(s, "_turn_end_hold_timer_gen", None) != s._turn_gen:
            s._turn_end_hold_timer_gen = s._turn_gen
            s._spawn_bg(self._steer_turn_end_holds_when_turn_ages(s._turn_gen))

    async def _steer_turn_end_holds_when_turn_ages(self, turn_gen: int) -> None:
        s = self.s
        started = getattr(s, "_turn_start", 0) or 0
        if started:
            age = asyncio.get_event_loop().time() - started
            await asyncio.sleep(max(0.0, TURN_END_HOLD_MAX_TURN_SECONDS - age))
        await s._lifecycle_lock.acquire()
        try:
            backend = s._backend
            if (s.status != AgentStatus.RUNNING or s._turn_gen != turn_gen
                    or s._compacting or backend is None
                    or getattr(backend, "deferred_interrupt_pending", False) is True):
                return
            await self.steer_turn_end_holds(
                backend, f"turn older than {TURN_END_HOLD_MAX_TURN_SECONDS // 60} min",
            )
        finally:
            s._lifecycle_lock.release()

    async def steer_turn_end_holds(
        self,
        backend,
        reason: str,
        *,
        trigger_provenance: MessageProvenance | None = None,
        receipt_flush: bool = False,
    ) -> int | None:
        """Steer every held row into the running turn as one block; the caller holds the
        lifecycle lock. None tells a receipt to defer before its own submission."""
        from app import mailbox
        from app.errtext import err_text as _err

        s = self.s
        try:
            held = await mailbox.claim_async(s.name, s.scope, turn_end_only=True)
        except Exception as error:
            s._log("error", f"mailbox: held messages stay for the turn end: {_err(error)}")
            return 0
        backgrounds = [m for m in held if m["provenance"].origin == "background_task"]
        if backgrounds:
            await run_write(mailbox.release_claim, [m["id"] for m in backgrounds])
            held = [m for m in held if m not in backgrounds]
        if not held:
            return 0
        turn_id = getattr(backend, "active_turn_id", None)
        turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
        rendered = _render_mailbox(_owner_first(held))
        deferred_acp_ack = (
            s.backend_type == "antigravity"
            and isinstance(getattr(backend, "_steer_queue", None), list)
        )
        async def _ack_held(accepted: bool) -> None:
            if not accepted:
                await run_write(mailbox.release_claim, [m["id"] for m in held])
                return
            plain = [m for m in held if m["provenance"].subtype == "codex_turn_end_hold"]
            receipts = [m for m in held if m not in plain]
            try:
                if s.backend_type == "codex" and plain and turn_id:
                    await self.write_turn_mailbox(mailbox.hold_as_codex_steer_backup, [m["id"] for m in plain], turn_id)
                elif plain:
                    receipts = held
                if receipts:
                    await self.complete_mailbox(receipts, ("steer", turn_id, False))
            except Exception as error:
                # The turn has the text; an expired claim re-sends it (at least once).
                s._log("error", f"mailbox: steered held messages not acknowledged: {_err(error)}")

        if s.backend_type == "antigravity":
            flush_prov = trigger_provenance or held[0]["provenance"]
            payload: object = InjectedMessage(rendered, flush_prov, "")
        else:
            payload = rendered
        try:
            from app.restart_drain import admit_execution

            admit_execution(s, kind="substep")
            s._exclude_skillcache_turn("steered")
            await backend.send(payload)
        except BaseException as error:
            if receipt_flush and s.backend_type == "codex":
                from app.backend_codex import CodexSteerTurnEndedError
                from app.message_deliveries import _direct_deferral, defer_held_steer

                if isinstance(error, CodexSteerTurnEndedError) or _direct_deferral(error, dispatched=True):
                    await self.write_turn_mailbox(defer_held_steer, s.id, held)
                    if (s._backend is backend and not backend.active_turn_id
                            and (s._listen_task is None or s._listen_task.done())):
                        s._finish_failed_running_turn("Codex refused held steer without a live listener")
                        await s._flush_turn_logs()
                    return None
            await run_write(mailbox.release_claim, [m["id"] for m in held])
            if not isinstance(error, Exception):
                raise
            s._log("error", f"mailbox: held messages stay for the turn end: {_err(error)}")
            return 0
        if deferred_acp_ack:
            backend.on_submission_settled(_ack_held)
        else:
            await _ack_held(True)
        s._log("status", f"mailbox: {len(held)} held message(s) steered into the "
                         f"running turn ({reason})")
        return len(held)

    def _idle_tail(self, live_pct: int, *, allow_auto_report: bool = True) -> None:
        """Обычное завершение простоя. Вынесено, чтобы его можно было доиграть после
        неудачной выдачи из ящика: иначе сессия зависает без авто-отчёта и гибернации."""
        s = self.s
        # Don't auto-report mid-flight: WAITING means a bg job (e.g. codex_review) is
        # still running and will wake the worker with its result — the turn isn't
        # really "done", so reporting now spams a half-status to the orchestrator.
        if allow_auto_report and s.status != AgentStatus.WAITING:
            self.fire_auto_report()
        elif ((allow_auto_report or not self._job_inputs) and s.on_idle and not s.is_orchestrator
              and getattr(s, "role", "") != "sub-orchestrator"):
            reason = "background jobs pending" if s.status == AgentStatus.WAITING else "server error retry pending"
            s._log("status", f"auto-report skipped: {reason}")

        if s._pending_messages:
            if not (s.backend_type == "codex" and s._overflow_compact_scheduled):
                s._spawn_bg(s._flush_pending())
            return

        s._hibernate.schedule()

    async def _deliver_mailbox(self, queued: list[dict] | None, live_pct: int = 0, *,
                               allow_auto_report: bool = True) -> None:
        """Гасить ПОСЛЕ фактической выдачи, а не при обнаружении (грабля #158).

        Цикл умеет переигрывать вход; флаг, погашенный в момент обнаружения, теряет
        сообщение именно на повторе — то есть под нагрузкой, когда оно нужнее всего.
        Поэтому `mark_delivered` стоит строго после успешного `send`, а на любом сбое
        строки остаются в ящике и выдадутся в конце следующего хода.
        """
        from app import mailbox
        from app.antigravity_acp import ensure_interactive_input, is_consumer_model
        from app.errtext import err_text
        s = self.s
        if queued is None:
            try:
                queued = await mailbox.claim_async(s.name, s.scope)
            except Exception as error:
                s._log("error", f"mailbox claim failed: {err_text(error)}")
                self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
                return
            if not queued:
                return
            if self.mailbox_held_by_stop():
                await run_write(mailbox.release_claim, [item["id"] for item in queued])
                return
        model = getattr(s, "model", "")
        provenance_override = None
        remaining_ids: list[int] = []
        if is_consumer_model(model):
            allowed: list[dict] = []
            rejected: list[dict] = []
            for item in queued:
                try:
                    ensure_interactive_input(model, item["provenance"], target_session=s)
                    allowed.append(item)
                except ValueError:
                    rejected.append(item)
            if rejected:
                await run_write(mailbox.quarantine_claims, rejected)
                s._log(
                    "status",
                    f"mailbox: {len(rejected)} сообщение(й) отклонены политикой "
                    "Antigravity и сняты с повторной выдачи",
                )
            if not allowed:
                self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
                return
            queued = allowed
            if len(queued) == 1:
                provenance_override = queued[0]["provenance"]
            else:
                candidate_prov = _mailbox_provenance(queued)
                try:
                    ensure_interactive_input(model, candidate_prov, target_session=s)
                except ValueError:
                    first_origin = queued[0]["provenance"].origin
                    compat = [queued[0]]
                    rest = []
                    for item in queued[1:]:
                        if item["provenance"].origin == first_origin and not rest:
                            compat.append(item)
                        else:
                            rest.append(item)
                    if len(compat) > 1:
                        try:
                            compat_prov = _mailbox_provenance(compat)
                            ensure_interactive_input(model, compat_prov, target_session=s)
                            provenance_override = compat_prov
                        except ValueError:
                            compat = queued[:1]
                            rest = queued[1:]
                            provenance_override = compat[0]["provenance"]
                    else:
                        provenance_override = compat[0]["provenance"]
                    queued = compat
                    remaining_ids = [m["id"] for m in rest]
                    await run_write(mailbox.release_claim, remaining_ids)

        ids = [m["id"] for m in queued]
        render = _render_mailbox

        # Recovery copies repeat input the chat already shows (logged at steer or
        # receipt preparation); the model still receives them, the chat does not.
        fresh = [
            m for m in queued
            if m["provenance"].subtype not in _CHAT_SHOWN_RECOVERY_SUBTYPES
        ]
        repeated = len(queued) - len(fresh)
        try:
            text = render(_owner_first(queued))
            chat_text = render(_owner_first(fresh)) if repeated else None
            if repeated:
                s._log(
                    "status",
                    f"mailbox: re-sending {repeated} message(s) from the interrupted "
                    "turn; they are shown above",
                )
            provenance = provenance_override or _mailbox_provenance(queued)
            # Rows stay claimed, not delivered, until the text is really submitted:
            # an in-memory queue would lose them with the process.
            extra = {"require_submit": True}
            # The rendered batch has only a mailbox range. Retain the actual wake
            # identities separately without changing authorship or the chat log.
            inputs = tuple(background_turns.mailbox_input(s, m["provenance"]) for m in queued)
            if any(map(background_turns.is_job_input, inputs)):
                extra["batch_inputs"] = inputs
            if chat_text is not None:
                extra["chat_text"] = chat_text
            route = await s.send(text, provenance=provenance, **extra)
        except asyncio.CancelledError:
            # `CancelledError` НЕ наследует `Exception` (3.8+): без отдельной ветки
            # отмена задачи оставляла бы строки под арендой до её протухания
            # (находка раунда 3 ревью реализации).
            await run_write(mailbox.release_claim, ids)
            raise
        except DeliveryDeferred as deferred:
            await self._defer_mailbox(ids, deferred)
            return
        except Exception as exc:
            from app.restart_drain import DrainingRefused

            if isinstance(exc, DrainingRefused):
                await run_write(mailbox.release_claim, ids)
                s._log("status", f"mailbox: {len(ids)} kept durably during drain")
                self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
                return
            if isinstance(exc, ValueError) and "antigravity_interactive_only" in str(exc):
                await run_write(mailbox.quarantine_claims, queued)
                s._log(
                    "status",
                    f"mailbox: {len(ids)} сообщение(й) отклонены политикой "
                    "Antigravity и сняты с повторной выдачи",
                )
                self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
                return
            # Возвращаем строки в ящик и ДОИГРЫВАЕМ обычный хвост простоя. Без этого
            # сессия оставалась бы без авто-отчёта и без гибернации, а сообщения —
            # без следующего конца хода, который мог бы их выдать: `wake=False`
            # будущего пробуждения не создаёт по построению.
            s._log("error", f"mailbox: выдача не удалась, пробуем эскалацию "
                            f"для {len(queued)}: {err_text(exc)}")
            # Эскалация с удержанием аренды (B12): освобождаем claim только если эскалация не удалась.
            try:
                from app.deps import manager as _mgr
                batch = InjectedMessage(text, provenance, f"mailbox:{ids[0]}:{ids[-1]}")
                route = await _mgr.send(s.id, batch, provenance=provenance, **extra)
            except asyncio.CancelledError:
                await run_write(mailbox.release_claim, ids)
                raise
            except DeliveryDeferred as deferred:
                await self._defer_mailbox(ids, deferred)
                return
            except Exception as esc:
                if isinstance(esc, ValueError) and "antigravity_interactive_only" in str(esc):
                    await run_write(mailbox.quarantine_claims, queued)
                    s._log(
                        "status",
                        f"mailbox: {len(ids)} сообщение(й) отклонены политикой "
                        "Antigravity и сняты с повторной выдачи",
                    )
                else:
                    await run_write(mailbox.release_claim, ids)
                    s._log("error", f"mailbox: эскалация тоже не удалась, {len(queued)} "
                                    f"ждут в ящике: {err_text(esc)}")
                self._idle_tail(live_pct, allow_auto_report=allow_auto_report)
                return
        await self.complete_mailbox(queued, route)
        if remaining_ids:
            s._spawn_bg(self._deliver_mailbox_when_free())

    def codex_turn_settling(self) -> bool:
        return (getattr(self.s, "backend_type", "") == "codex" and
                getattr(getattr(self.s, "_backend", None), "turn_settling", False) is True)

    async def _defer_mailbox(self, ids: list[int], reason: BaseException) -> None:
        """Return the rows to the mailbox and deliver them once the session is free."""
        from app import mailbox

        await run_write(mailbox.release_claim, ids)
        self.s._log("status", f"mailbox: {len(ids)} kept for after this step ({reason})")
        self.s._spawn_bg(self._deliver_mailbox_when_free())

    async def _deliver_mailbox_when_free(self) -> None:
        # A running turn claims the rows itself when it ends; compaction has no turn
        # end, so this waiter covers it. Dying with the process loses nothing: the
        # rows are still in the mailbox for the next turn end.
        from app.restart_drain import is_draining

        s = self.s
        for _ in range(MAILBOX_DEFER_POLLS):
            listener = getattr(s, "_listen_task", None)
            if self.codex_turn_settling() and isinstance(listener, asyncio.Task) and not listener.done():
                await asyncio.wait({listener}, timeout=1)
            else:
                await asyncio.sleep(1)
            if is_draining():
                return
            if (s._compacting or getattr(s, "_overflow_compact_scheduled", False)
                    or s.status == AgentStatus.RUNNING or self.codex_turn_settling()):
                continue
            if self.mailbox_held_by_stop():
                # Stop came while this waiter polled: the rows wait for the next turn.
                return
            await self._deliver_mailbox(None)
            return

    def schedule_context_compaction(self, live_pct: int) -> None:
        """Run both automatic compaction decisions from one validated context."""
        from app.restart_drain import is_draining

        if is_draining():
            return
        s = self.s
        if getattr(s, "_request_too_large", False) is True:
            return
        from app.runtime_registry import get_runtime
        if not get_runtime(s.backend_type).capabilities.automated_prompts:
            threshold_pct = _auto_compact_threshold_pct(s)
            if live_pct >= threshold_pct:
                s._log(
                    "status",
                    f"Automatic compaction disabled by runtime policy; owner manual compaction required ({live_pct}% >= {threshold_pct}%)",
                )
            return
        if self._compact_codex_before_limit():
            return
        if live_pct >= _auto_compact_threshold_pct(s):
            if s._auto_compact_window_blocked(live_pct):
                return
            if s._compacting:
                return
            s._cancel_precompact_timer("critical_context")
            s._log(
                "status",
                f"critical auto-compact triggered ({live_pct}%): "
                "running immediately; configured window does not apply",
            )
            if s.backend_type == "codex":
                s._spawn_bg(s._auto_compact(delay_seconds=0, snapshot=s._codex_compact_snapshot()))
            else:
                s._spawn_bg(s._auto_compact(delay_seconds=0))
            return
        s._schedule_precompact_timer(live_pct)
        if (
            live_pct > 90
            and s.backend_type != "codex"
            and not s.is_orchestrator
            and not s._compacting
        ):
            # Workers auto-compact to stay operational; orchestrators are left for
            # the user to compact manually since they hold long-running session state.
            # Codex app-server compacts the current thread natively; replacing that
            # thread with Orchestra's generic handoff loses native thread continuity.
            s._log("status", f"auto-compact triggered ({live_pct}%)")
            s._spawn_bg(s._auto_compact())

    def _compact_codex_before_limit(self, *, before_send: bool = False) -> bool:
        """Compact a Codex thread between turns before Codex does it inside the next one.

        True means the decision is taken here (compaction started, already running,
        postponed); False falls through to the generic thresholds. The night window
        does not apply: an in-turn compaction costs the owner minutes of a frozen turn
        (owner 02.11.2026, "да делай все"). Messages arriving meanwhile are queued by
        `_overflow_compact_scheduled`, exactly as before an overflow compaction.
        At a turn end the owner's Stop wins; `before_send` is the new message after it
        (or after a limit change, a cooldown, a turn that grew past the limit), which
        would otherwise start a turn that Codex compacts inside.
        """
        from app.restart_drain import is_draining
        from app.session import auto_compact_enabled

        if is_draining():
            return False
        s = self.s
        if getattr(s, "_request_too_large", False) is True:
            return False
        measured = _codex_pre_limit_threshold(s)
        if measured is None or not auto_compact_enabled():
            return False
        tokens, limit, threshold = measured
        if tokens < threshold:
            return False
        if (s.status == AgentStatus.RUNNING or s._compacting
                or s._overflow_compact_scheduled
                or (s._manually_interrupted and not before_send)):
            return True
        # A durable delivery retries send() on wake. Never arm its queue barrier
        # again for a cold/closed backend: the send itself owns reconnection.
        if not s._codex_auto_compact_ready() and not self.codex_turn_settling():
            return True
        retry_at = s._codex_pre_limit_retry_at
        retry_in = retry_at - time.monotonic()
        if retry_in > 0:
            if s._codex_pre_limit_postpone_logged != retry_at:
                s._codex_pre_limit_postpone_logged = retry_at
                s._log(
                    "status",
                    f"codex pre-limit compact postponed {math.ceil(retry_in)}s: the "
                    f"previous one did not bring context below {threshold} tokens",
                )
            return True
        s._cancel_precompact_timer("codex_pre_limit")
        s._overflow_compact_scheduled = True
        s._log(
            "status",
            f"codex pre-limit compact: context {tokens} tokens >= "
            f"{CODEX_PRE_LIMIT_COMPACT_PCT}% of Codex auto-compact limit {limit}; "
            + ("compacting before this message" if before_send
               else "compacting between turns"),
        )
        snapshot = s._codex_compact_snapshot()
        released = False

        def release(_task=None):
            nonlocal released
            if released:
                return
            released = True
            s._overflow_compact_scheduled = False

            def flush(_done=None):
                if (s._pending_messages and not s._compacting
                        and s._turn_start_cancel_gen == snapshot.stop_gen):
                    s._spawn_bg(s._flush_pending())

            listener = s._listen_task
            if (self.codex_turn_settling() and isinstance(listener, asyncio.Task)
                    and not listener.done()):
                # The bounded wait expired. The listener owns the durable wake;
                # send() also needs its iterator closed before flushing memory.
                if s._pending_messages:
                    listener.add_done_callback(flush)
            else:
                flush()
                s._wake_durable_message_deliveries()

        task = s._spawn_bg(self._run_codex_pre_limit_compact(
            threshold, snapshot, release, before_send=before_send,
        ))
        # Cancellation before the first coroutine step bypasses its finally.
        if isinstance(task, asyncio.Task):
            task.add_done_callback(release)
        return True

    async def _run_codex_pre_limit_compact(
        self, threshold: int, snapshot, release, *, before_send: bool = False,
    ) -> None:
        s = self.s
        try:
            result = await s._run_scheduled_compact(snapshot, before_send=before_send)
        except Exception as error:
            logger.warning(f"[{s.name}] codex pre-limit compact failed: {error}")
            result = {"ok": False, "mode": "native"}
        finally:
            release()
        # Only an attempted native compaction counts; a refused start (a turn won the
        # race) is retried at the next turn end.
        if (result.get("mode") != "native" or snapshot.stop_gen != s._turn_start_cancel_gen
                or snapshot.turn_gen != s._turn_gen
                or snapshot.identity != s._codex_compact_snapshot().identity):
            return
        after = s._last_context.get("total_tokens")
        if (not result.get("ok") or not s._last_context.get("known")
                or type(after) is not int or after >= threshold):
            s._codex_pre_limit_retry_at = (
                time.monotonic() + CODEX_PRE_LIMIT_COMPACT_COOLDOWN_SECONDS
            )

async def _push_kesha_inbox_if_subscribed(
    session_id: str,
    session_name: str,
    scope: str,
    *,
    ok: bool,
    stop_reason: str,
    summary_text: str,
) -> None:
    """Push compact worker/handoff completion back to Kesha HTTP inbox (fail-soft)."""
    import os
    import sys
    try:
        from app.db import get_session, kv_delete, kv_get
        if kv_get(f"kesha_notify:{session_id}") != "1":
            return
        row = get_session(session_id)
        if row and (row.get("is_orchestrator") or row.get("role") in {"orchestrator", "sub-orchestrator"}):
            kv_delete(f"kesha_notify:{session_id}")
            return
    except Exception:
        return
    if "pytest" in sys.modules and not os.environ.get("ORCHESTRA_ALLOW_KESHA_INBOX_TEST"):
        return
    token = (os.environ.get("KESHA_INBOX_TOKEN") or os.environ.get("INTERNAL_TOKEN") or "").strip()
    if not token:
        return
    inbox_url = os.environ.get("KESHA_INBOX_URL", "http://127.0.0.1:18081/inbox").strip().rstrip("/")
    if not inbox_url.endswith("/inbox"):
        inbox_url += "/inbox"
    status_emoji = "✅" if ok else "⚠️"
    clean_text = (summary_text or "").strip()
    if len(clean_text) > 3500:
        clean_text = clean_text[:3497].rstrip() + "..."
    body_msg = (
        f"{status_emoji} Воркер `{session_name}` ({scope or '?'}) завершил ход ({stop_reason})."
        + (f"\n\n{clean_text}" if clean_text else "")
    )
    try:
        import aiohttp
        from app.http_connector import client_session
        timeout = aiohttp.ClientTimeout(total=5)
        async with client_session(timeout=timeout) as client:
            async with client.post(
                inbox_url,
                json={"sender": session_name, "message": body_msg},
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                if resp.status >= 400:
                    logger.warning(f"[{session_name}] Kesha inbox push HTTP {resp.status} -> {inbox_url}")
                else:
                    try:
                        from app.db import kv_delete
                        kv_delete(f"kesha_notify:{session_id}")
                    except Exception:
                        pass
    except Exception as exc:
        logger.warning(f"[{session_name}] Kesha inbox push failed: {type(exc).__name__}: {exc}")

