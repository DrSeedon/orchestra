"""CostTracker — turn cost/token accounting system over AgentSession state.

The session holds durable totals. The tracker remembers gaps in a live
cumulative cost stream so reconciliation is never priced as a single turn.
"""

import math
from typing import TYPE_CHECKING

from app.usage_contract import (
    DeferredContext,
    KnownContext,
    TurnUsage,
    UnknownContext,
    current_context,
    deferred_context,
)

if TYPE_CHECKING:
    from app.session import AgentSession


class CostTracker:
    def __init__(self, s: "AgentSession") -> None:
        self.s = s
        self._cost_gap = False
        self._last_relay_terminal = ""

    @property
    def direct_relay_turns(self) -> bool:
        return (getattr(self.s, "backend_type", None) in ("codex", "grok")
                and (getattr(self.s, "model", "") or "").startswith("hub-"))

    def restore_relay_terminal(self, event_id: str) -> None:
        """A runner can replay the unacknowledged terminal after restart."""
        self._last_relay_terminal = event_id

    def adopt_session_id(self, sid: str | None) -> bool:
        """Switch to the native session id; True when it changed."""
        s = self.s
        if not sid or sid == s.session_id:
            return False
        # SDK reports cost_usd cumulative per session_id — reset baseline
        # when a new session starts (e.g. after compact creates a fresh session)
        self._cost_gap = False
        s._last_cost = 0.0
        s._last_cost_cached = 0.0
        s._context_cost = 0.0
        s.session_id = sid
        return True

    def apply_turn_result(
        self, meta: dict, usage: TurnUsage | None = None, *, estimated: bool = False,
    ) -> tuple[bool, str, int]:
        """Update session_id, costs, token totals from turn metadata."""
        s = self.s
        ok = meta.get("ok", True)
        sr = meta.get("stop_reason", "unknown")
        nt = meta.get("num_turns", 0)
        s._last_turn_ok = ok
        s._last_stop_reason = sr
        event_id = meta.get("event_id")
        if event_id and nt and self.direct_relay_turns:
            if event_id == self._last_relay_terminal:
                s._turn_cost = 0.0
                return ok, sr, 0
            self._last_relay_terminal = event_id

        self.adopt_session_id(meta.get("session_id"))
        new_cost = meta.get("cost_usd", 0)
        cost_unaccounted = meta.get("cost_unaccounted") is True or new_cost is None
        if type(new_cost) not in (int, float) or not math.isfinite(new_cost):
            new_cost = 0.0
            cost_unaccounted = True
        is_delta = bool(meta.get("cost_is_delta"))
        cached_delta = meta.get("cached_cost_is_delta") is True
        if cached_delta and meta.get("billing_mode") != "free":
            cached = meta.get("cost_usd_cached")
            if type(cached) in (int, float) and math.isfinite(cached) and cached >= 0:
                s.cost_usd_cached += cached
        if not is_delta and meta.get("provider_cost_cumulative"):
            if cost_unaccounted or new_cost < s._last_cost:
                # A falling same-session total cannot prove a fresh billing epoch.
                self._cost_gap = cost_unaccounted = True
                meta["cost_unaccounted"] = True
            elif self._cost_gap:
                # Reconcile the session below, but the difference spans multiple turns.
                self._cost_gap = False
                meta["cost_unaccounted"] = True
        # Claude SDK reports cumulative session cost; CodexBackend normalizes its own
        # cumulative thread counters to a per-turn delta before emitting metadata.
        if meta.get("billing_mode") == "free":
            s._turn_cost = 0.0
        elif cost_unaccounted:
            # The provider did not report a complete amount. Keep the known cumulative
            # baseline in step without presenting an incomplete total as this turn's cost.
            s._turn_cost = 0.0
            if not is_delta:
                baseline = meta.get("cost_baseline_usd")
                if isinstance(baseline, (int, float)) and not isinstance(baseline, bool):
                    s._last_cost = baseline
                    s._last_cost_cached = baseline
        else:
            s._turn_cost = max(0, new_cost) if is_delta else max(0, new_cost - s._last_cost)
            s.cost_usd += s._turn_cost
            s._context_cost += s._turn_cost
            s._session_cost += s._turn_cost
            if not cached_delta:
                new_cost_cached = meta.get("cost_usd_cached") or 0
                s.cost_usd_cached += max(0, new_cost_cached if is_delta else new_cost_cached - s._last_cost_cached)
            # Estimates have their own per-turn cost and do not establish provider totals.
            if not estimated:
                s._last_cost = 0.0 if is_delta else new_cost
                if not cached_delta:
                    s._last_cost_cached = 0.0 if is_delta else new_cost_cached
            if meta.get("cost_unaccounted"):
                s._turn_cost = 0.0
        s.total_turns += nt
        if meta.get("usage_scope") in ("session", "interval"):
            return ok, sr, nt
        aggregate = usage.aggregate if usage is not None else None
        s.total_input_tokens += (
            aggregate.input_tokens if aggregate else meta.get("input_tokens", 0)
        )
        s.total_output_tokens += (
            aggregate.output_tokens if aggregate else meta.get("output_tokens", 0)
        )
        s.total_cache_read_tokens += (
            aggregate.cache_read_tokens if aggregate else meta.get("cache_read", 0)
        )
        s.total_cache_create_tokens += (
            aggregate.cache_create_tokens if aggregate else meta.get("cache_create", 0)
        )
        return ok, sr, nt

    def update_context_from_turn(
        self, meta: dict, usage: TurnUsage | None = None,
    ) -> tuple[bool, str | None]:
        """Update context stats and return whether compaction has valid input."""
        s = self.s
        if usage is not None:
            context = usage.current
        elif meta.get("context_deferred"):
            context = deferred_context(
                meta.get("max_tokens"),
                str(meta.get("context_source") or "external"),
            )
        elif meta.get("context_known") is True:
            context = current_context(
                meta.get("context_tokens"),
                meta.get("max_tokens"),
                percentage=meta.get("context_pct"),
            )
        else:
            try:
                max_tokens = max(0, int(meta.get("max_tokens") or 0))
            except (TypeError, ValueError, OverflowError):
                max_tokens = 0
            context = UnknownContext(
                max_tokens,
                str(
                    meta.get("context_unknown_reason")
                    or "turn_end omitted a valid typed current context"
                ),
            )

        if isinstance(context, KnownContext):
            s._last_context["percentage"] = context.percentage
            s._last_context["total_tokens"] = context.tokens
            s._last_context["max_tokens"] = context.max_tokens
            s._last_context["known"] = True
            known = True
            reason = None
        elif isinstance(context, DeferredContext):
            if context.max_tokens:
                s._last_context["max_tokens"] = context.max_tokens
            known = s._context_is_known()
            reason = None
        else:
            s._last_context["percentage"] = 0
            s._last_context["total_tokens"] = 0
            if context.max_tokens:
                s._last_context["max_tokens"] = context.max_tokens
            s._last_context["known"] = False
            known = False
            reason = context.reason

        normalized = meta.get("normalized_usage")
        if not isinstance(normalized, dict):
            normalized = usage.aggregate.derived() if usage is not None else {}
        accuracy = normalized.get("accuracy", meta.get("accuracy", "reported"))
        cache_hit = meta.get("cache_hit")
        fraction = normalized.get("cache_read_fraction")
        if accuracy == "unknown":
            cache_hit = None
        elif type(fraction) in (int, float) and 0 <= fraction <= 1:
            cache_hit = round(fraction * 100, 2)
        elif type(cache_hit) not in (int, float) or not math.isfinite(cache_hit):
            cache_hit = None
            counts = (meta.get("input_tokens"), meta.get("cache_read"), meta.get("cache_create", 0))
            if all(type(count) is int and count >= 0 for count in counts) and sum(counts) > 0:
                cache_hit = round(100 * (counts[1] / sum(counts)), 2)
        s._last_context["cache_hit"] = cache_hit
        s._last_context["cache_hit_accuracy"] = (
            "unknown" if cache_hit is None else "estimated" if accuracy == "estimated" else "reported"
        )
        s._last_context["cache_read"] = meta.get("cache_read", 0)
        s._last_context["cache_create"] = meta.get("cache_create", 0)
        return known, reason
