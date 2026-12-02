"""Schedule and execute subscription-limit wake-ups."""

import asyncio
import json
import logging
import math
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.db import (
    _conn,
    bg_finish_trigger,
    bg_get_active_all,
    bg_claim_trigger,
    bg_update_config,
    get_all_sessions,
)
from app.errtext import err_text
from app.events import MessageProvenance
from app.session_state import AgentStatus, platform_interruption_notice

logger = logging.getLogger(__name__)

WAKE_ACTION = "wake_subscription_limited"
WAKE_JOB_PREFIX = "wake-limit-"
WAKE_STAGGER_SECONDS = 10
MANUAL_ACTION_URL = "https://claude.ai/settings/usage"
WAKE_MESSAGE_PREFIX = "[system wake:"
ANTHROPIC_BASE_WINDOWS = ("five_hour", "seven_day")
CODEX_PROVIDERS = frozenset({"codex", "codex_spark"})
ANTIGRAVITY_PROVIDERS = frozenset({"antigravity_gemini", "antigravity_3p", "antigravity_argon"})
ANTIGRAVITY_WAKE_BUFFER_SECONDS = 15
WAKE_AUTO_DEBOUNCE_SECONDS = 60
WAKE_RETRY_DELAY_SECONDS = 120
WAKE_RETRY_MAX_ATTEMPTS = 5
LIMIT_MARK_TTL_SECONDS = 15
TURN_WINDOW_ENDS = 4
_marks_cache: tuple[float, dict] = (float('-inf'), {})
_marks_lock = threading.Lock()
_marks_refreshing = False
_schedule_lock = asyncio.Lock()
_last_auto_schedule: datetime | None = None


_TURN_CONTENT_TYPES = frozenset({"user_message", "text", "thinking", "tool", "tool_result"})


def _is_limit_wake_log(row: dict) -> bool:
    detail = row.get("origin_detail")
    return (
        row.get("origin") == "system"
        and isinstance(detail, dict)
        and detail.get("subtype") == "limit_wake"
    )


def _is_interruption_recovery_log(row: dict) -> bool:
    detail = row.get("origin_detail")
    return (
        row.get("origin") == "system"
        and isinstance(detail, dict)
        and detail.get("subtype") in ("restart", "runtime_reconnect")
    )


def _not_worth_waking(ordered: list[dict], previous_key, latest_key, key) -> bool:
    """True when nobody who needs the session answered woke the limit-stopped turn.

    Either the turn was started only by incidental platform/system notices (a rules_link
    reminder burned the weekly limit and waking it again cost another empty turn), or the
    owner interrupted the session after the limit stop.
    Recovery notices continue existing work and must remain eligible for another reset.
    """
    triggers = [
        row for row in ordered
        if row["type"] == "user_message"
        and (previous_key is None or key(row) > previous_key)
        and key(row) <= latest_key
        and not _is_limit_wake_log(row)
    ]
    if triggers and all(
        row.get("origin") in ("platform", "system")
        and not _is_interruption_recovery_log(row)
        for row in triggers
    ):
        return True
    return any(
        (previous_key is None or key(row) > previous_key)
        and row["type"] == "status" and row["content"] == "interrupt requested"
        and not any(later["type"] == "user_message" and key(row) < key(later) <= latest_key
                    for later in ordered)
        for row in ordered
    )


def _provider_limits(logs: list[dict]) -> list[dict]:
    records = []
    for row in logs:
        if row["type"] != "provider_limit":
            continue
        try:
            record = json.loads(row["content"])
        except (ValueError, TypeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _latest_limit_turn(logs: list[dict]) -> tuple[str, int] | None:
    info = _latest_limit_info(logs)
    return info[:2] if info else None


def _latest_limit_info(logs: list[dict]) -> tuple[str, int, str | None] | None:
    """(kind, turn log id, reset moment the provider itself named in its refusal)."""
    use_timestamps = all(row.get("ts") for row in logs)
    key = (
        (lambda row: (row["ts"], row["id"]))
        if use_timestamps
        else (lambda row: row["id"])
    )
    ordered = sorted(logs, key=key)
    turn_ends = [
        row for row in ordered
        if row["type"] == "status" and row["content"].startswith("turn ended")
    ]
    if not turn_ends:
        return None
    latest = turn_ends[-1]
    latest_key = key(latest)
    if any(
        key(row) > latest_key
        and row["type"] == "user_message"
        and not _is_limit_wake_log(row)
        for row in ordered
    ):
        return None
    # A turn end repeated within moments with nothing of its own between the two ends
    # (V-953: `sales` logged two ends 3 s apart, the limit rows sat before the first)
    # belongs to the same turn: merge the empty windows backwards.
    boundary = len(turn_ends) - 2
    while boundary >= 0 and not any(
        key(turn_ends[boundary]) < key(row) <= latest_key
        and row["type"] in _TURN_CONTENT_TYPES | {"provider_limit"}
        for row in ordered
    ):
        boundary -= 1
    previous_key = key(turn_ends[boundary]) if boundary >= 0 else None
    turn_logs = [
        row for row in ordered
        if (previous_key is None or key(row) > previous_key)
        and key(row) <= latest_key
        and row["type"] in {"provider_limit", "error", "status"}
    ]
    limits = _provider_limits(turn_logs)
    if limits:
        if _not_worth_waking(ordered, previous_key, latest_key, key):
            return None
        rejected = next((limit for limit in reversed(limits) if limit.get("status") == "rejected"), None)
        if rejected is None:
            return None
        reset = rejected.get("resets_at")
        reset_at = (
            datetime.fromtimestamp(reset, timezone.utc).isoformat()
            if isinstance(reset, (int, float)) and reset > 0 else None
        )
        return (
            "overage" if rejected.get("rate_limit_type") == "overage" else "timed",
            latest["id"],
            reset_at,
        )
    # Old sessions have only platform-written error/status rows. Never reconstruct
    # a monthly limit from assistant text, even when a legacy banner looks exact.
    if "stop_sequence" not in latest["content"]:
        return None
    terminal_marker = any(
        row["type"] in {"error", "status"}
        and "subscription limit — ждём сброса квоты" in row["content"].lower()
        for row in turn_logs
    )
    if not terminal_marker:
        return None
    monthly = any(
        "monthly spend limit" in row["content"].lower()
        for row in turn_logs
    )
    return ("monthly" if monthly else "timed", latest["id"], None)


def find_limit_stopped_agents(
    sessions: list[dict],
    logs_by_session: dict[str, list[dict]],
) -> list[dict]:
    """Return idle agents whose most recent completed turn hit a subscription limit."""
    from app.quota_gate import quota_bucket_for_model

    result = []
    for session in sessions:
        if session.get("status") in {"running", "starting", "archived"}:
            continue
        try:
            provider = quota_bucket_for_model(session["model"])
        except ValueError:
            continue
        if provider is None:
            continue
        limit = _latest_limit_info(logs_by_session.get(session["id"], []))
        if not limit:
            continue
        kind, turn_id, reset_at = limit
        # Codex refusal records bind recovery to the interrupted task/runtime.
        # A model/task/branch switch must never turn an old refusal into new work.
        records = _provider_limits(logs_by_session.get(session["id"], []))
        binding = records[-1].get("wake_binding") if records else None
        if records and records[-1].get("provider") == "codex" and provider not in CODEX_PROVIDERS:
            continue
        if provider in CODEX_PROVIDERS and records and records[-1].get("provider") != "codex":
            continue
        if records and records[-1].get("provider") == "antigravity" and provider not in ANTIGRAVITY_PROVIDERS:
            continue
        if provider in ANTIGRAVITY_PROVIDERS and records and records[-1].get("provider") not in {None, "antigravity"}:
            continue
        binding = binding if isinstance(binding, dict) else None
        if provider in CODEX_PROVIDERS and binding is not None and any(
            (bool(session.get(field)) if field == "needs_switch" else session.get(field) or "")
            != (bool(value) if field == "needs_switch" else value or "")
            for field, value in binding.items()
        ):
            continue
        result.append({
            **session,
            "limit_kind": kind,
            "provider": provider,
            "limit_turn_id": turn_id,
            **({"limit_wake_binding": binding} if binding is not None else {}),
            **({"limit_provider_turn_id": records[-1].get("provider_turn_id")}
               if provider in CODEX_PROVIDERS and records else {}),
            **({"limit_reset_at": reset_at} if reset_at else {}),
        })
    return result


def _parse_reset(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _antigravity_provider_envelope(
    provider: str,
    *,
    now: datetime | None = None,
) -> dict:
    """Build local Antigravity readiness envelope without contacting Google."""
    from app.models import is_provider_disabled
    from app.provider_safety import get_antigravity_cooldown
    from app.routes import system

    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    disabled = is_provider_disabled("antigravity")
    if disabled:
        return {
            "fresh": False,
            "usage": None,
            "error": "antigravity provider is disabled",
            "disabled": True,
            "cooldown_until": None,
        }
    cooldown = get_antigravity_cooldown(now=now_dt.timestamp())
    cooldown_until = (
        datetime.fromtimestamp(float(cooldown["until"]), timezone.utc).isoformat()
        if cooldown is not None else None
    )
    snapshot = system._provider_usage_snapshot(
        None,
        None,
        None,
        system._antigravity_usage_cache.get("data"),
        system._antigravity_usage_cache.get("five_hour"),
    )
    provider_usage = snapshot.get(provider)
    return {
        "fresh": True,
        "usage": provider_usage if isinstance(provider_usage, dict) else None,
        "error": None,
        "disabled": False,
        "cooldown_until": cooldown_until,
    }


def provider_readiness(
    provider_envelope: dict,
    provider: str,
    *,
    now: datetime | None = None,
) -> dict:
    """Return the single capacity decision used by planning and delivery."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if provider in ANTIGRAVITY_PROVIDERS:
        if provider_envelope.get("disabled"):
            return {
                "state": "unavailable",
                "reason": provider_envelope.get("error") or "antigravity provider is disabled",
            }
        cooldown_until = _parse_reset(provider_envelope.get("cooldown_until"))
        if provider_envelope.get("error") and (cooldown_until is None or cooldown_until <= now):
            return {
                "state": "unavailable",
                "reason": str(provider_envelope["error"]),
            }
        future_resets: list[datetime] = []
        if cooldown_until is not None and cooldown_until > now:
            future_resets.append(cooldown_until)
        usage = provider_envelope.get("usage")
        windows = usage.get("windows") if isinstance(usage, dict) else None
        if isinstance(windows, list):
            for window in windows:
                if not isinstance(window, dict):
                    continue
                util = window.get("utilization")
                if isinstance(util, bool) or not isinstance(util, (int, float)) or util < 100:
                    continue
                reset = _parse_reset(window.get("resets_at"))
                if reset is not None and reset > now:
                    future_resets.append(reset)
        if future_resets:
            reason = (
                "antigravity quota cooldown active"
                if cooldown_until is not None and cooldown_until > now
                else "provider capacity is exhausted"
            )
            return {
                "state": "reset",
                "reason": reason,
                "reset_at": max(future_resets).isoformat(),
            }
        return {
            "state": "available",
            "reason": "antigravity quota reset completed",
        }

    if not provider_envelope.get("fresh"):
        return {
            "state": "unavailable",
            "reason": provider_envelope.get("error")
            or "fresh provider usage unavailable",
        }

    usage = provider_envelope.get("usage")
    if not isinstance(usage, dict):
        return {"state": "unavailable", "reason": "provider usage missing"}
    windows = usage.get("windows")
    if not isinstance(windows, list):
        return {"state": "unavailable", "reason": "usage windows missing"}

    if provider == "anthropic":
        by_id = {
            window.get("id"): window
            for window in windows
            if isinstance(window, dict)
        }
        required = []
        for window_id in ANTHROPIC_BASE_WINDOWS:
            window = by_id.get(window_id)
            if not isinstance(window, dict) or not isinstance(
                window.get("utilization"), (int, float)
            ):
                return {
                    "state": "unavailable",
                    "reason": f"required {window_id} usage is incomplete",
                }
            required.append(window)

        exhausted = [
            window for window in required if window["utilization"] >= 100
        ]
        if not exhausted:
            return {"state": "available", "reason": "base capacity is open"}

        resets = [_parse_reset(window.get("resets_at")) for window in exhausted]
        if any(reset is None for reset in resets):
            return {
                "state": "manual",
                "reason": "base capacity has no timed reset",
            }
        # A window whose own reset moment has passed has rolled over even while the
        # provider's usage snapshot still shows the old 100% (V-953: at 10:30:00.001
        # the refresh was one tick stale and the whole cohort was dropped as "manual").
        future = [reset for reset in resets if reset > now]
        if not future:
            return {
                "state": "available",
                "reason": "exhausted windows have passed their reset",
            }
        return {
            "state": "reset",
            "reason": "base capacity is exhausted",
            "reset_at": max(future).isoformat(),
        }

    if provider in CODEX_PROVIDERS:
        # The provider can omit a window, but an explicitly unknown/malformed
        # window cannot be discarded while another window authorizes a wake.
        if not windows or any(
            not isinstance(window, dict)
            or isinstance(window.get("utilization"), bool)
            or not isinstance(window.get("utilization"), (int, float))
            or not math.isfinite(window["utilization"])
            or not 0 <= window["utilization"] <= 100
            for window in windows
        ):
            return {"state": "unavailable", "reason": "provider usage windows are incomplete"}
        exhausted = [window for window in windows if window["utilization"] >= 100]
        if not exhausted:
            return {"state": "available", "reason": "provider capacity is open"}
        future = [reset for window in exhausted
                  if (reset := _parse_reset(window.get("resets_at"))) is not None and reset > now]
        if future:
            return {"state": "reset", "reason": "provider capacity is exhausted",
                    "reset_at": max(future).isoformat()}
        return {"state": "unavailable", "reason": "capacity reset is not yet confirmed"}

    observed = [
        window
        for window in windows
        if isinstance(window, dict)
        and isinstance(window.get("utilization"), (int, float))
    ]
    if not observed:
        return {
            "state": "unavailable",
            "reason": "provider usage windows are incomplete",
        }
    exhausted = [
        window for window in observed if window["utilization"] >= 100
    ]
    if not exhausted:
        return {"state": "available", "reason": "provider capacity is open"}
    parsed = [_parse_reset(window.get("resets_at")) for window in exhausted]
    future = [reset for reset in parsed if reset is not None and reset > now]
    if future:
        return {
            "state": "reset",
            "reason": "provider capacity is exhausted",
            "reset_at": max(future).isoformat(),
        }
    if any(reset is not None for reset in parsed):
        return {
            "state": "available",
            "reason": "exhausted windows have passed their reset",
        }
    return {
        "state": "unavailable",
        "reason": "exhausted windows have no future reset",
    }


def build_wake_plan(
    agents: list[dict],
    provider_envelopes: dict,
    *,
    now: datetime | None = None,
) -> dict:
    """Classify every stopped agent from current provider capacity."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    schedules = []
    manual = []
    unavailable = []
    for provider in sorted({agent["provider"] for agent in agents}):
        provider_agents = sorted(
            (agent for agent in agents if agent["provider"] == provider),
            key=lambda agent: agent["name"],
        )
        readiness = provider_readiness(
            provider_envelopes.get(provider) or {
                "fresh": False,
                "usage": None,
                "error": "fresh provider usage unavailable",
            },
            provider,
            now=now,
        )
        agent_targets = [
            {
                "id": agent["id"],
                "name": agent["name"],
                "scope": agent["scope"],
                "limit_turn_id": agent["limit_turn_id"],
            }
            for agent in provider_agents
        ]
        names = [agent["name"] for agent in provider_agents]
        if readiness["state"] in {"available", "reset"}:
            # The provider's own refusal named a reset moment: it proves the limit even
            # when usage reads 99% (V-953), so the wake never fires before that moment.
            floors = [
                reset for reset in (
                    _parse_reset(agent.get("limit_reset_at")) for agent in provider_agents
                ) if reset is not None and reset > now
            ]
            if floors and provider not in CODEX_PROVIDERS:
                latest = max(floors)
                known = _parse_reset(readiness.get("reset_at"))
                readiness = {
                    **readiness,
                    "state": "reset",
                    "reset_at": max(latest, known or latest).isoformat(),
                }
            schedules.append({
                "provider": provider,
                "reason": (
                    "available_now"
                    if readiness["state"] == "available"
                    else "base_reset"
                ),
                "reset_at": readiness.get("reset_at"),
                "agents": agent_targets,
            })
        elif readiness["state"] == "manual":
            manual.append({
                "provider": provider,
                "reason": readiness["reason"],
                "agents": names,
                "manual_action_url": (
                    MANUAL_ACTION_URL if provider == "anthropic" else None
                ),
            })
        else:
            unavailable.append({
                "provider": provider,
                "reason": readiness["reason"],
                "agents": names,
            })

    manual_agents = sorted(
        name for group in manual for name in group["agents"]
    )
    unavailable_agents = sorted(
        name for group in unavailable for name in group["agents"]
    )
    return {
        "schedules": schedules,
        "manual": manual,
        "unavailable": unavailable,
        "warnings": [],
        "manual_agents": manual_agents,
        "manual_action_url": MANUAL_ACTION_URL if manual_agents else None,
        "unavailable_agents": unavailable_agents,
    }


def _decode_detail(row: dict) -> dict:
    if isinstance(row.get("origin_detail"), str):
        try:
            row["origin_detail"] = json.loads(row["origin_detail"])
        except ValueError:
            row["origin_detail"] = None
    return row


def _load_limit_stopped_agents() -> list[dict]:
    """Candidates read through the per-session index, never the whole log table.

    The previous window-function scan over every `turn ended` row took 27 s on a cold
    page cache (V-955); a descending walk of `idx_logs_session` per eligible session
    touches only the last few turns. Bodies are read only for the row types the
    classifier actually inspects.
    """
    from app.quota_gate import quota_bucket_for_model

    eligible = []
    for session in get_all_sessions():
        if session.get("status") in {"running", "starting", "archived"}:
            continue
        try:
            if quota_bucket_for_model(session["model"]) is None:
                continue
        except ValueError:
            continue
        eligible.append(session)
    logs_by_session: dict[str, list[dict]] = {}
    with _conn() as connection:
        for session in eligible:
            ends = connection.execute(
                "SELECT id FROM logs WHERE session_id=? AND type='status' "
                "AND content LIKE 'turn ended%' ORDER BY id DESC LIMIT ?",
                (session["id"], TURN_WINDOW_ENDS),
            ).fetchall()
            if not ends:
                continue
            rows = connection.execute(
                "SELECT id, ts, type, origin, origin_detail, "
                "CASE WHEN type IN ('provider_limit','error','status') THEN content ELSE '' END AS content "
                "FROM logs WHERE session_id=? AND id >= ? ORDER BY ts, id",
                (session["id"], ends[-1]["id"] if len(ends) == TURN_WINDOW_ENDS else 0),
            ).fetchall()
            logs_by_session[session["id"]] = [_decode_detail(dict(row)) for row in rows]
    return find_limit_stopped_agents(eligible, logs_by_session)


def _active_wake_jobs() -> list[dict]:
    result = []
    for job in bg_get_active_all():
        try:
            config = json.loads(job["config"])
        except (json.JSONDecodeError, TypeError):
            continue
        if config.get("action") == WAKE_ACTION:
            result.append({**job, "config": config})
    return result


def _codex_wake_id(agent: dict) -> str:
    turn = agent.get("limit_provider_turn_id") or agent["limit_turn_id"]
    return str(uuid5(NAMESPACE_URL, f"orchestra:limit-wake:{agent['id']}:{agent.get('session_id')}:{turn}"))


def _wake_generation(agent: dict) -> str:
    return (f"session={agent['id']}|task={agent.get('task_id', '')}|"
            f"branch={agent.get('branch', '')}|needs_switch={int(bool(agent.get('needs_switch')))}")


def _codex_wait_decision(model: str, reason: str):
    from app.quota_gate import evaluate_worker_admission

    # A local parking decision, not a fabricated provider observation. The usual
    # weekly admission decision is evaluated separately before release/submission.
    return replace(evaluate_worker_admission(model, {}, {}), state="blocked",
                   utilization=100, reason=reason, valid_until=time.time() + 5)


def is_codex_wake_ref(ref: str) -> bool:
    """Durable owner of a limit_wake: only Codex continuations are queued as a
    `limit_wake` delivery keyed by their ref; Claude timer tokens never are. Keyed
    by the receipt, not the session's current backend, so a Codex receipt stays
    Codex-owned (and is refused) after the session switches to Claude."""
    if not ref:
        return False
    with _conn() as connection:
        return connection.execute(
            "SELECT 1 FROM message_deliveries WHERE delivery_id=? AND source_principal='limit_wake'",
            (ref,),
        ).fetchone() is not None


def validate_codex_wake(session, token: str) -> dict:
    """Revalidate under the send lifecycle lock, including after awaited admission."""
    from app import tm
    from app.message_deliveries import TargetTaskChangedError

    agent = next((agent for agent in _load_limit_stopped_agents()
                  if agent["id"] == session.id and _codex_wake_id(agent) == token), None)
    if (agent is None or agent["provider"] not in CODEX_PROVIDERS
            or not agent.get("limit_wake_binding")
            or session.status not in {AgentStatus.IDLE, AgentStatus.WAITING}
            or getattr(session, "_manually_interrupted", False)
            or getattr(session, "_compacting", False)
            or getattr(session, "needs_switch", False)
            or any((getattr(session, field, "") or "") != (agent.get(field) or "")
                   for field in ("model", "task_id", "branch", "session_id"))):
        raise TargetTaskChangedError("limit continuation no longer belongs to the interrupted turn")
    generation = getattr(session, "_codex_limit_wake_generation", None)
    if generation is not None and generation != (session._turn_gen, session._turn_start_cancel_gen):
        raise TargetTaskChangedError("a newer runtime generation superseded limit continuation")
    with _conn() as connection:
        # A newer accepted user/agent instruction wins even before its runner
        # has written user_message. System/platform notices are incidental.
        newer = connection.execute(
            "SELECT 1 FROM message_deliveries WHERE target_session_id=? "
            "AND delivery_id!=? AND origin IN ('user','agent') "
            "AND state!='CANCELLED' AND created_at>="
            "COALESCE((SELECT MIN(ts) FROM logs WHERE session_id=? AND type='provider_limit' "
            "AND CASE WHEN json_valid(content) THEN json_extract(content,'$.provider_turn_id') END=?),"
            "(SELECT ts FROM logs WHERE id=?)) LIMIT 1",
            (session.id, token, session.id, agent.get("limit_provider_turn_id"), agent["limit_turn_id"]),
        ).fetchone()
    if newer:
        raise TargetTaskChangedError("new instruction superseded limit continuation")
    if agent.get("task_id"):
        with tm._conn() as connection:
            project = tm.get_project_by_scope(connection, agent["scope"].rstrip("/"))
            task = tm.resolve_task_ref(connection, agent["task_id"], project["id"]) if project else None
            if task and task["status"] in {"done", "cancelled"}:
                raise TargetTaskChangedError("interrupted task is already closed")
    return agent


async def codex_wake_admission(model: str, *, is_orchestrator: bool = False):
    """Confirm provider capacity; apply policy admission only to ordinary workers."""
    from app.quota_gate import (
        evaluate_worker_admission, get_worker_admission, quota_bucket_for_model,
        session_requires_quota,
    )
    from app.routes.system import current_provider_usage

    provider = quota_bucket_for_model(model)
    try:
        snapshot = await current_provider_usage(provider=provider, force_refresh=True)
        readiness = provider_readiness({"fresh": True, "usage": snapshot.get(provider)}, provider)
        # The shared display projection omits malformed windows. Inspect provider
        # evidence too, so an explicitly unknown second window cannot disappear.
        raw = (snapshot.get("codex") or {}).get("raw_payload")
        if isinstance(raw, dict):
            by_id = raw.get("rateLimitsByLimitId") or {}
            limits = (by_id.get("codex_bengalfox") if provider == "codex_spark"
                      else by_id.get("codex") or raw.get("rateLimits")) or {}
            for window_id in ("primary", "secondary"):
                window = limits.get(window_id)
                if window is None:
                    continue
                value = window.get("usedPercent") if isinstance(window, dict) else None
                duration = window.get("windowDurationMins") if isinstance(window, dict) else None
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or not 0 <= value <= 100
                        or isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0):
                    readiness = {"state": "unavailable", "reason": "provider usage windows are incomplete"}
    except Exception as error:
        return _codex_wait_decision(model, f"fresh capacity unavailable: {err_text(error)}")
    if readiness["state"] != "available":
        return _codex_wait_decision(model, readiness["reason"])
    if not session_requires_quota("codex", is_orchestrator=is_orchestrator):
        # Capacity was confirmed above. Exemption does not invent a usage sample.
        return replace(evaluate_worker_admission(model, {}, {}), state="available",
                       gated=False, release_status="open",
                       reason="provider capacity confirmed; orchestrator policy exemption",
                       reason_key="orchestrator_exempt",
                       valid_until=time.time() + 5)
    return await get_worker_admission(model)


async def queue_codex_limit_wakes(agents: list[dict] | None = None) -> int:
    """Give each Codex refusal one existing durable queue owner, with no poll timer."""
    from app.message_deliveries import accept_message_delivery

    queued = 0
    for agent in agents if agents is not None else _load_limit_stopped_agents():
        if (agent["provider"] not in CODEX_PROVIDERS or not agent.get("limit_wake_binding")
                or not agent.get("limit_provider_turn_id")):
            continue
        token = _codex_wake_id(agent)
        with _conn() as connection:
            existing = connection.execute(
                "SELECT 1 FROM message_deliveries WHERE delivery_id=?", (token,),
            ).fetchone()
        if existing:
            continue  # Includes cancelled, submitted and ambiguous receipts.
        message = (f"{WAKE_MESSAGE_PREFIX}{token}] Subscription capacity is available again. "
                   + platform_interruption_notice("subscription limit", agent.get("task_id") or ""))
        await accept_message_delivery(
            delivery_id=token, source_principal="limit_wake", source_name="system",
            source_scope=agent["scope"], target_session_id=agent["id"], target_name=agent["name"],
            target_scope=agent["scope"], target_task_id=agent.get("task_id") or "",
            target_generation=_wake_generation(agent), message=message, rendered_message=message,
            provenance=MessageProvenance(origin="system", senders=("system",),
                                         subtype="limit_wake", ref=token),
            quota_wait=_codex_wait_decision(agent["model"], "waiting for confirmed subscription capacity"),
        )
        queued += 1
    return queued


def _mark_for(agent: dict, jobs: list[dict]) -> dict:
    if agent["provider"] in CODEX_PROVIDERS and agent.get("limit_provider_turn_id"):
        with _conn() as connection:
            receipt = connection.execute(
                "SELECT state FROM message_deliveries WHERE delivery_id=?", (_codex_wake_id(agent),),
            ).fetchone()
        if receipt:
            pending = receipt["state"] in {"WAITING_QUOTA", "QUEUED", "PREPARING"}
            return {
                "state": "scheduled" if pending else "no_timer",
                "wake_at": None,
                "label": ("⏳ лимит, продолжение в очереди; ждём свежую квоту и допуск"
                          if pending else f"⏳ продолжение: {receipt['state']}; повтор автоматически не отправляется"),
            }
    for job in jobs:
        config = job["config"]
        if config.get("provider") != agent["provider"]:
            continue
        targets = config.get("agents") or []
        for position, target in enumerate(targets):
            if (
                target.get("id") == agent["id"]
                and target.get("limit_turn_id") == agent["limit_turn_id"]
            ):
                base = _parse_reset(job.get("trigger_at"))
                if base is None:
                    break
                wake_at = base + timedelta(seconds=position * WAKE_STAGGER_SECONDS)
                return {
                    "state": "scheduled",
                    "wake_at": wake_at.isoformat(),
                    "label": f"⏳ лимит, проснётся ~{wake_at:%H:%M} UTC",
                }
    if agent["limit_kind"] == "monthly":
        reason = "месячный лимит, нужно ручное действие"
    else:
        reason = "таймер ещё не создан"
    return {
        "state": "no_timer",
        "wake_at": None,
        "label": f"⏳ лимит, сам не проснётся: {reason}",
    }


def _compute_marks() -> dict[str, dict]:
    jobs = _active_wake_jobs()
    return {
        agent["id"]: _mark_for(agent, jobs) for agent in _load_limit_stopped_agents()
    }


def limit_wake_marks(*, fresh: bool = False) -> dict[str, dict]:
    """session id -> wake mark for every agent a subscription limit stopped.

    Read from the same candidate scan and the same wake timers the scheduler uses
    (V-955), so the dashboard and list_agents cannot disagree with what will happen.
    `fresh=True` computes inline. Otherwise this returns the last ready value at once and,
    when it is stale, recomputes in a background thread: the listings are polled every
    few seconds and must never wait for the scan (V-955 measurement: 27 s cold).
    """
    global _marks_cache
    if fresh:
        marks = _compute_marks()
        _marks_cache = (time.monotonic(), marks)
        return marks
    request_marks_refresh()
    return _marks_cache[1]


def request_marks_refresh(*, force: bool = False) -> None:
    """Start a background recomputation unless one runs or the value is still fresh."""
    global _marks_refreshing
    with _marks_lock:
        stale = time.monotonic() - _marks_cache[0] >= LIMIT_MARK_TTL_SECONDS
        if _marks_refreshing or not (stale or force):
            return
        _marks_refreshing = True

    def work() -> None:
        global _marks_cache, _marks_refreshing
        try:
            marks = _compute_marks()
            _marks_cache = (time.monotonic(), marks)
        except Exception as error:
            logger.warning("limit wake marks refresh failed: %s", err_text(error))
            _marks_cache = (time.monotonic(), _marks_cache[1])
        finally:
            _marks_refreshing = False

    threading.Thread(target=work, name="limit-wake-marks", daemon=True).start()


def safe_limit_wake_marks() -> dict[str, dict]:
    """Listing decoration must never break or delay the listing itself."""
    try:
        return limit_wake_marks()
    except Exception as error:
        logger.warning("limit wake marks unavailable: %s", err_text(error))
        return {}


def wake_status() -> dict:
    agents = _load_limit_stopped_agents()
    jobs = _active_wake_jobs()
    monthly = sorted(
        agent["name"] for agent in agents if agent["limit_kind"] == "monthly"
    )
    scheduled = []
    for job in jobs:
        config = job["config"]
        targets = config.get("agents") or []
        scheduled.append({
            "provider": config.get("provider"),
            "reason": config.get("reason") or "base_reset",
            "reset_at": job.get("trigger_at"),
            "agents": [target.get("name") for target in targets if target.get("name")],
            "agent_count": len(targets),
            "preserved": False,
        })
    return {
        "candidate_count": len(agents),
        "monthly_agents": monthly,
        "manual_action_url": MANUAL_ACTION_URL if monthly else None,
        "scheduled": scheduled,
        "manual": [],
        "unavailable": [],
        "warnings": [],
    }


async def _drain_pending_session_writes() -> None:
    """Wait briefly for queued session log/status writes before scanning SQLite."""
    try:
        from app import deps
    except Exception:
        return
    manager = getattr(deps, "manager", None)
    sessions = getattr(manager, "sessions", None)
    if not isinstance(sessions, dict) or not sessions:
        return
    pending = []
    for session in list(sessions.values()):
        persist_task = getattr(session, "_persist_task", None)
        if persist_task is not None and not persist_task.done():
            pending.append(persist_task)
        log_futures = getattr(session, "_log_futures", None)
        if log_futures:
            pending.extend(fut for fut in list(log_futures) if not fut.done())
    if not pending:
        return
    try:
        async with asyncio.timeout(1.0):
            await asyncio.gather(*pending, return_exceptions=True)
    except (TimeoutError, Exception):
        pass


async def sync_antigravity_limit_wakes(agents: list[dict] | None = None) -> int:
    """Ensure every quota-interrupted Antigravity session has a durable one-shot wake timer.

    Runs without touching Google's quota endpoint and outside Claude's 60s refresh
    debounce so concurrent Antigravity sessions interrupted seconds apart are all
    merged into the provider's single deduplicated wake job.
    """
    from app import db as _db
    from app.bg_jobs import bg_manager

    async with _schedule_lock:
        all_agents = agents if agents is not None else _load_limit_stopped_agents()
        agy_agents = [agent for agent in all_agents if agent["provider"] in ANTIGRAVITY_PROVIDERS]
        existing_jobs = [
            job for job in _active_wake_jobs()
            if job["config"].get("provider") in ANTIGRAVITY_PROVIDERS
        ]
        existing_wakes = _db.list_antigravity_quota_wakes()
        active_ids = {agent["id"] for agent in agy_agents}
        for row in existing_wakes:
            if row["session_id"] not in active_ids:
                _db.clear_antigravity_quota_wake(row["session_id"])
        if not agy_agents:
            if bg_manager is not None:
                for job in existing_jobs:
                    await bg_manager.cancel(job["id"])
            return 0
        for agent in agy_agents:
            _db.record_antigravity_quota_wake(
                agent["id"],
                agent["provider"],
                limit_turn_id=agent["limit_turn_id"],
                reset_at=agent.get("limit_reset_at"),
            )
        if bg_manager is None:
            return len(agy_agents)
        now = datetime.now(timezone.utc)
        providers = sorted({agent["provider"] for agent in agy_agents})
        envelopes = {
            provider: _antigravity_provider_envelope(provider, now=now)
            for provider in providers
        }
        plan = build_wake_plan(agy_agents, envelopes, now=now)
        existing_by_provider = {
            job["config"].get("provider"): job for job in existing_jobs
        }
        planned_providers = set()
        scheduled_agents = 0
        for schedule in plan["schedules"]:
            provider = schedule["provider"]
            planned_providers.add(provider)
            scheduled_agents += len(schedule["agents"])
            old_job = existing_by_provider.get(provider)
            desired_pairs = [
                (target["id"], target["limit_turn_id"])
                for target in schedule["agents"]
            ]
            if old_job is not None:
                old_cfg = old_job["config"]
                old_pairs = [
                    (target.get("id"), target.get("limit_turn_id"))
                    for target in old_cfg.get("agents") or []
                ]
                if (
                    old_pairs == desired_pairs
                    and old_cfg.get("reason") == schedule["reason"]
                    and old_cfg.get("reset_at") == schedule.get("reset_at")
                ):
                    continue
            reset = _parse_reset(schedule.get("reset_at"))
            delay = (
                0.1
                if schedule["reason"] == "available_now"
                else max(0.1, (reset - now).total_seconds() + ANTIGRAVITY_WAKE_BUFFER_SECONDS)
            )
            result = await bg_manager.create(
                "timer",
                {
                    "delay_seconds": delay,
                    "action": WAKE_ACTION,
                    "provider": provider,
                    "reason": schedule["reason"],
                    "reset_at": schedule.get("reset_at"),
                    "agents": schedule["agents"],
                },
                "",
                "__system__",
                "__system__",
                "__global__",
                "dashboard",
                replace_key=f"{WAKE_JOB_PREFIX}{provider}",
            )
            if result.get("error"):
                raise RuntimeError(result["error"])
        for job in existing_jobs:
            if job["config"].get("provider") not in planned_providers:
                await bg_manager.cancel(job["id"])
        request_marks_refresh(force=True)
        return scheduled_agents


async def schedule_wake_auto() -> None:
    """Debounced automatic entry point used when a turn ends on a subscription limit.

    The manual dashboard button calls schedule_wake_after_reset directly and is never
    debounced — a human clicked it deliberately.
    """
    global _last_auto_schedule
    await _drain_pending_session_writes()
    # Every refused Codex and Antigravity turn gets a durable owner even inside
    # Claude's debounce window. Recovery also invokes this from the existing quota sweep.
    try:
        await queue_codex_limit_wakes()
    except Exception as error:
        logger.warning("Codex wake acceptance failed: %s", err_text(error))
    try:
        await sync_antigravity_limit_wakes()
    except Exception as error:
        logger.warning("Antigravity wake sync failed: %s", err_text(error))
    now = datetime.now(timezone.utc)
    if (
        _last_auto_schedule is not None
        and (now - _last_auto_schedule).total_seconds() < WAKE_AUTO_DEBOUNCE_SECONDS
    ):
        return
    # Stamped BEFORE the await: a burst of limited agents lands in one event-loop
    # tick, and stamping afterwards would let every one of them through into its
    # own force_refresh of provider usage.
    _last_auto_schedule = now
    try:
        await schedule_wake_after_reset()
    except Exception as error:
        # Waking is best-effort and must never break the turn that triggered it.
        logger.warning("automatic wake scheduling failed: %s", err_text(error))


async def schedule_wake_after_reset() -> dict:
    """Freshly classify candidates and atomically replace provider wake timers."""
    from app import db as _db
    from app.bg_jobs import bg_manager
    from app.routes.system import current_provider_usage

    async with _schedule_lock:
        agents = _load_limit_stopped_agents()
        await queue_codex_limit_wakes(agents)
        agents = [agent for agent in agents if agent["provider"] not in CODEX_PROVIDERS]
        agy_active_ids = {
            agent["id"] for agent in agents if agent["provider"] in ANTIGRAVITY_PROVIDERS
        }
        for row in _db.list_antigravity_quota_wakes():
            if row["session_id"] not in agy_active_ids:
                _db.clear_antigravity_quota_wake(row["session_id"])
        for agent in agents:
            if agent["provider"] in ANTIGRAVITY_PROVIDERS:
                _db.record_antigravity_quota_wake(
                    agent["id"],
                    agent["provider"],
                    limit_turn_id=agent["limit_turn_id"],
                    reset_at=agent.get("limit_reset_at"),
                )
        existing_jobs = _active_wake_jobs()
        existing_by_provider = {
            job["config"].get("provider"): job
            for job in existing_jobs
            if job["config"].get("provider")
        }
        providers = sorted({agent["provider"] for agent in agents})
        envelopes = {}
        now = datetime.now(timezone.utc)
        for provider in providers:
            if provider in ANTIGRAVITY_PROVIDERS:
                envelopes[provider] = _antigravity_provider_envelope(provider, now=now)
                continue
            try:
                snapshot = await current_provider_usage(
                    provider=provider,
                    force_refresh=True,
                )
                provider_usage = snapshot.get(provider)
                if not isinstance(provider_usage, dict):
                    raise ValueError(
                        f"fresh {provider} usage payload is missing"
                    )
            except Exception as error:
                logger.warning("wake usage refresh failed for %s: %s", provider, error)
                envelopes[provider] = {
                    "fresh": False,
                    "usage": None,
                    "error": err_text(error),
                }
            else:
                envelopes[provider] = {
                    "fresh": True,
                    "usage": provider_usage,
                    "error": None,
                }

        now = datetime.now(timezone.utc)
        plan = build_wake_plan(agents, envelopes, now=now)
        scheduled = []
        planned_providers = set()
        for schedule in plan["schedules"]:
            provider = schedule["provider"]
            planned_providers.add(provider)
            reset = _parse_reset(schedule.get("reset_at"))
            buffer_s = (
                ANTIGRAVITY_WAKE_BUFFER_SECONDS
                if provider in ANTIGRAVITY_PROVIDERS
                else 0.0
            )
            delay = (
                0.1
                if schedule["reason"] == "available_now"
                else max(0.1, (reset - now).total_seconds() + buffer_s)
            )
            result = await bg_manager.create(
                "timer",
                {
                    "delay_seconds": delay,
                    "action": WAKE_ACTION,
                    "provider": provider,
                    "reason": schedule["reason"],
                    "reset_at": schedule.get("reset_at"),
                    "agents": schedule["agents"],
                },
                "",
                "__system__",
                "__system__",
                "__global__",
                "dashboard",
                replace_key=f"{WAKE_JOB_PREFIX}{provider}",
            )
            if result.get("error"):
                raise RuntimeError(result["error"])
            scheduled.append({
                "provider": provider,
                "reason": schedule["reason"],
                "reset_at": schedule.get("reset_at"),
                "agents": [agent["name"] for agent in schedule["agents"]],
                "preserved": False,
            })

        unavailable = [
            {**group, "agents": list(group["agents"])}
            for group in plan["unavailable"]
        ]
        warnings = list(plan["warnings"])
        failed_providers = {
            provider
            for provider, envelope in envelopes.items()
            if not envelope["fresh"] and provider not in planned_providers
        }
        active_after_refresh = {}
        if failed_providers:
            active_after_refresh = {
                job["id"]: job for job in _active_wake_jobs()
            }
        for provider in failed_providers:
            old_job = existing_by_provider.get(provider)
            if not old_job or old_job["id"] not in active_after_refresh:
                continue
            old_job = active_after_refresh[old_job["id"]]
            old_targets = old_job["config"].get("agents") or []
            old_pairs = {
                (target.get("id"), target.get("limit_turn_id"))
                for target in old_targets
            }
            current_targets = [
                agent for agent in agents if agent["provider"] == provider
            ]
            covered = [
                agent["name"]
                for agent in current_targets
                if (agent["id"], agent["limit_turn_id"]) in old_pairs
            ]
            uncovered = [
                agent["name"]
                for agent in current_targets
                if (agent["id"], agent["limit_turn_id"]) not in old_pairs
            ]
            for group in list(unavailable):
                if group["provider"] != provider:
                    continue
                group["agents"] = uncovered
                if not uncovered:
                    unavailable.remove(group)
                break
            scheduled.append({
                "provider": provider,
                "reason": old_job["config"].get("reason") or "base_reset",
                "reset_at": old_job.get("trigger_at"),
                "agents": covered,
                "stored_agents": [
                    target.get("name")
                    for target in old_targets
                    if target.get("name")
                ],
                "preserved": True,
            })
            if uncovered:
                warnings.append({
                    "provider": provider,
                    "reason": (
                        "usage refresh failed; existing timer does not cover "
                        "the current limited turn"
                    ),
                    "agents": uncovered,
                })

        for job in existing_jobs:
            provider = job["config"].get("provider")
            if provider in failed_providers:
                continue
            if provider not in planned_providers:
                await bg_manager.cancel(job["id"])

        manual_agents = sorted(
            name for group in plan["manual"] for name in group["agents"]
        )
        unavailable_agents = sorted(
            name for group in unavailable for name in group["agents"]
        )
        decision = {
            "candidate_count": len(agents),
            "scheduled_count": len(scheduled),
            "scheduled": scheduled,
            "manual": plan["manual"],
            "unavailable": unavailable,
            "warnings": warnings,
            "manual_agents": manual_agents,
            "manual_action_url": MANUAL_ACTION_URL if manual_agents else None,
            "unavailable_agents": unavailable_agents,
        }
        decision["state"] = wake_status()
        return decision


def _wake_token_seen(session_id: str, token: str) -> bool:
    with _conn() as connection:
        row = connection.execute(
            "SELECT 1 FROM logs WHERE session_id=? AND type='user_message' "
            "AND origin='system' "
            "AND json_extract(origin_detail, '$.subtype')='limit_wake' "
            "AND json_extract(origin_detail, '$.ref')=? LIMIT 1",
            (session_id, token),
        ).fetchone()
    return row is not None


def _persist_deliveries(
    job_id: str,
    config: dict,
    deliveries: dict,
    output: str,
) -> None:
    config["deliveries"] = deliveries
    if not bg_update_config(job_id, config, output):
        raise RuntimeError("wake job is no longer triggering")


async def _rearm_wake(
    config: dict,
    provider: str,
    deliveries: dict,
    *,
    delay_seconds: float | None = None,
    reset_at: str | None = None,
) -> str:
    """The cohort was not woken because capacity looked closed: try again, never drop it.

    A one-shot job that gives up silently strands every agent that the limit cut off
    (V-953); the attempts are bounded so a really dead provider cannot loop forever.
    """
    from app.bg_jobs import bg_manager

    attempt = int(config.get("attempt") or 0) + 1
    remaining = [
        agent for agent in config.get("agents") or []
        if (deliveries.get(agent["id"]) or {}).get("state") != "delivered"
    ]
    if not remaining:
        return ""
    if attempt > WAKE_RETRY_MAX_ATTEMPTS:
        return f"; gave up after {WAKE_RETRY_MAX_ATTEMPTS} retries ({len(remaining)} agents not woken)"
    retry_delay = (
        max(1.0, float(delay_seconds))
        if isinstance(delay_seconds, (int, float)) and delay_seconds > 0
        else WAKE_RETRY_DELAY_SECONDS
    )
    result = await bg_manager.create(
        "timer",
        {
            "delay_seconds": retry_delay,
            "action": WAKE_ACTION,
            "provider": provider,
            "reason": config.get("reason") or "base_reset",
            "reset_at": reset_at or config.get("reset_at"),
            "attempt": attempt,
            "agents": remaining,
        },
        "",
        "__system__",
        "__system__",
        "__global__",
        "dashboard",
        replace_key=f"{WAKE_JOB_PREFIX}{provider}",
    )
    if result.get("error"):
        return f"; retry could not be scheduled: {result['error']}"
    return f"; retry {attempt}/{WAKE_RETRY_MAX_ATTEMPTS} in {int(round(retry_delay))}s for {len(remaining)} agents"


async def run_wake_job(
    job_id: str,
    config: dict,
    session_manager,
    *,
    stagger_seconds: float = WAKE_STAGGER_SECONDS,
) -> None:
    """Wake a persisted cohort, stopping immediately if capacity closes again."""
    from app import db as _db

    if not bg_claim_trigger(job_id):
        return
    provider = config["provider"]
    if provider in CODEX_PROVIDERS:
        # Migrate pre-existing Codex timers into the same turn-keyed queue owner.
        # Their historical claimed/send outcome is not proof of non-submission.
        deliveries = config.get("deliveries") or {}
        eligible = {
            target["id"]: target["limit_turn_id"]
            for target in config.get("agents") or []
            if target["id"] not in deliveries
        }
        agents = [agent for agent in _load_limit_stopped_agents()
                  if eligible.get(agent["id"]) == agent["limit_turn_id"]]
        queued = await queue_codex_limit_wakes(agents)
        bg_finish_trigger(job_id, f"queued {queued} Codex continuations")
        return
    target_turns = {
        agent["id"]: agent["limit_turn_id"]
        for agent in config.get("agents") or []
    }
    deliveries = config.setdefault("deliveries", {})
    sent = [
        agent_id
        for agent_id, delivery in deliveries.items()
        if delivery.get("state") == "delivered"
    ]
    outcome = ""
    capacity_closed = False
    rearm_delay: float | None = None
    rearm_reset_at: str | None = None
    try:
        targets = config.get("agents") or []
        for index, target in enumerate(targets):
            if provider in ANTIGRAVITY_PROVIDERS:
                now_dt = datetime.now(timezone.utc)
                readiness = provider_readiness(
                    _antigravity_provider_envelope(provider, now=now_dt),
                    provider,
                    now=now_dt,
                )
                if readiness["state"] != "available":
                    next_reset = _parse_reset(readiness.get("reset_at"))
                    if next_reset is not None and next_reset > now_dt:
                        rearm_delay = max(
                            float(ANTIGRAVITY_WAKE_BUFFER_SECONDS),
                            (next_reset - now_dt).total_seconds() + ANTIGRAVITY_WAKE_BUFFER_SECONDS,
                        )
                        rearm_reset_at = readiness.get("reset_at")
            else:
                from app.routes.system import current_provider_usage

                try:
                    provider_usage = await current_provider_usage(
                        provider=provider,
                        force_refresh=True,
                    )
                    provider_snapshot = provider_usage.get(provider)
                except Exception as error:
                    readiness = provider_readiness(
                        {
                            "fresh": False,
                            "usage": None,
                            "error": err_text(error),
                        },
                        provider,
                    )
                else:
                    readiness = provider_readiness(
                        {
                            "fresh": True,
                            "usage": provider_snapshot,
                            "error": None,
                        },
                        provider,
                    )
            if readiness["state"] != "available":
                outcome = f"stopped: {provider}: {readiness['reason']}"
                capacity_closed = True
                break

            current = {
                agent["id"]: agent for agent in _load_limit_stopped_agents()
            }
            for awakened_id in sent:
                agent = current.get(awakened_id)
                if (
                    agent
                    and agent["provider"] == provider
                    and agent["limit_turn_id"] > target_turns[awakened_id]
                ):
                    outcome = f"stopped: {agent['name']} hit the limit again"
                    break
            if outcome:
                break

            target_id = target["id"]
            delivery = deliveries.get(target_id) or {}
            if delivery.get("state") == "delivered":
                continue
            if delivery.get("state") == "claimed":
                if _wake_token_seen(target_id, delivery["token"]):
                    delivery["state"] = "delivered"
                    if provider in ANTIGRAVITY_PROVIDERS:
                        _db.clear_antigravity_quota_wake(target_id, expected_token=delivery["token"])
                    if target_id not in sent:
                        sent.append(target_id)
                    _persist_deliveries(
                        job_id,
                        config,
                        deliveries,
                        f"woke {len(sent)} agents",
                    )
                    continue
                if provider in ANTIGRAVITY_PROVIDERS:
                    _db.release_antigravity_quota_wake_token(target_id, delivery["token"])
                deliveries.pop(target_id, None)

            agent = current.get(target["id"])
            if not agent or agent["limit_turn_id"] != target["limit_turn_id"]:
                if provider in ANTIGRAVITY_PROVIDERS:
                    _db.clear_antigravity_quota_wake(target_id)
                continue
            session = await session_manager.ensure_loaded(
                target["name"], target["scope"]
            )
            if (not session or session.status == AgentStatus.RUNNING
                    or getattr(session, "_manually_interrupted", False) is True):
                if provider in ANTIGRAVITY_PROVIDERS and session and getattr(session, "_manually_interrupted", False) is True:
                    _db.clear_antigravity_quota_wake(target_id)
                continue
            token = uuid4().hex
            deliveries[target_id] = {"state": "claimed", "token": token}
            _persist_deliveries(
                job_id,
                config,
                deliveries,
                f"claiming {target['name']}",
            )
            if provider in ANTIGRAVITY_PROVIDERS:
                _db.claim_antigravity_quota_wake(
                    target_id,
                    token,
                    provider=provider,
                    limit_turn_id=target["limit_turn_id"],
                    reset_at=agent.get("limit_reset_at") or config.get("reset_at"),
                )
                message = (
                    f"{WAKE_MESSAGE_PREFIX}{token}] Antigravity quota reset completed after your previous turn "
                    "was stopped by Individual quota reached. "
                    + platform_interruption_notice("Antigravity Individual quota reached", agent.get("task_id") or "")
                    + " Continue your interrupted task from where you left off."
                )
            else:
                message = (
                    f"{WAKE_MESSAGE_PREFIX}{token}] Subscription capacity is available again. "
                    + platform_interruption_notice("subscription limit", agent.get("task_id") or "")
                )
            try:
                provenance = MessageProvenance(
                    origin="system", senders=("system",),
                    subtype="limit_wake", ref=token,
                )
                await session_manager.send(
                    session.id, message, provenance=provenance,
                )
            except Exception as delivery_error:
                # Непроснувшийся воркер — это остановленная работа, а не косметика (#30).
                # Запись в состоянии джоба остаётся, но у неё появляется адресат.
                if provider in ANTIGRAVITY_PROVIDERS:
                    _db.release_antigravity_quota_wake_token(target_id, token)
                from app.notify import report_undelivered

                outcome = await report_undelivered(
                    session_manager,
                    scope=target["scope"],
                    worker=target["name"],
                    what="пробуждение после сброса лимита",
                    reason=f"{type(delivery_error).__name__}: {delivery_error}",
                    dedupe_key=f"wake:{job_id}:{target_id}",
                )
                deliveries.pop(target_id, None)
                _persist_deliveries(
                    job_id,
                    config,
                    deliveries,
                    f"delivery failed for {target['name']}; {outcome}",
                )
                raise
            if provider in ANTIGRAVITY_PROVIDERS:
                _db.clear_antigravity_quota_wake(target_id, expected_token=token)
            deliveries[target_id]["state"] = "delivered"
            sent.append(target_id)
            _persist_deliveries(
                job_id,
                config,
                deliveries,
                f"woke {len(sent)} agents",
            )
            if stagger_seconds and index < len(targets) - 1:
                await asyncio.sleep(stagger_seconds)
    except Exception as error:
        logger.exception("wake job %s failed", job_id)
        from app.db import bg_fail_job

        bg_fail_job(job_id, str(error)[:500])
        raise
    else:
        if capacity_closed:
            outcome += await _rearm_wake(
                config,
                provider,
                deliveries,
                delay_seconds=rearm_delay,
                reset_at=rearm_reset_at,
            )
        summary = outcome or f"woke {len(sent)} agents"
        bg_finish_trigger(job_id, summary)
