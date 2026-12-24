"""Read-only usage analytics aggregations."""

from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from statistics import median

from app.db import _conn
from app.models import PROVIDER_METADATA, cache_policy_for_runtime
from app.usage_contract import AggregateUsage, usage_for_runtime


# One table drives every provider decision here: bucketing rows AND picking the cache window
# for cold-start scoring. Both used to be hand-written binaries ending in `ELSE 'claude'`, so
# a new runtime silently joined the Claude Max pool and was scored against Claude's TTL —
# which would have hidden the whole point of running Grok on a separate quota.
# Hub identity is independent of its execution runtime. Otherwise explicit runtime ids
# win; model prefixes are only used for legacy rows whose runtime column is empty.
_PROVIDERS = tuple(PROVIDER_METADATA)
_FALLBACK_PROVIDER = "unknown"


def _provider_case(runtime_col: str, model_col: str) -> str:
    """SQL that buckets a usage row by runtime — one decision, two call sites."""
    runtime_branches = " ".join(
        f"WHEN {runtime_col} = '{provider}' THEN '{provider}'"
        for provider in _PROVIDERS
        if provider != _FALLBACK_PROVIDER
    )
    legacy_branches = " ".join(
        f"WHEN COALESCE({runtime_col}, '') = '' "
        f"AND {model_col} LIKE '{prefix}%' THEN '{provider}'"
        for provider, metadata in PROVIDER_METADATA.items()
        for prefix in metadata.legacy_model_prefixes
    )
    return (
        f"CASE WHEN {model_col} LIKE 'hub-%' THEN 'hub' {runtime_branches} {legacy_branches} "
        f"ELSE '{_FALLBACK_PROVIDER}' END"
    )


# A persistent cache is never cold from elapsed time alone: the threshold is unreachable.
_NEVER_COLD_SECONDS = 10**9


def _cache_ttl_case() -> tuple[str, tuple[int, ...]]:
    """SQL CASE + bound TTLs for cold-start scoring, in _PROVIDERS order."""
    branches = " ".join(
        f"WHEN provider = '{p}' THEN ?"
        for p in _PROVIDERS
        if p != _FALLBACK_PROVIDER
    )
    ttls = tuple(
        _NEVER_COLD_SECONDS if cache_policy_for_runtime(p)["cache_persistent"]
        else int(cache_policy_for_runtime(p)["cache_ttl_seconds"])
        for p in _PROVIDERS
    )
    return f"CASE {branches} ELSE ? END", ttls


_PROVIDER_SQL = _provider_case("COALESCE(s.backend_type, '')", "s.model")
_PROVIDER_SQL_USAGE = _provider_case("u.runtime", "u.model")

_STATUS_TAIL = "SUBSTR(l.content, INSTR(l.content, '$') + 1)"
_STATUS_AMOUNT = f"SUBSTR({_STATUS_TAIL}, 1, INSTR({_STATUS_TAIL}, ' turn') - 1)"

_OBSERVED_TURNS_CTE = f"""
WITH observed_turns AS MATERIALIZED (
    SELECT u.ts,
           u.session_id,
           COALESCE(s.name, u.session_id) AS name,
           COALESCE(NULLIF(u.scope, ''), s.scope, '') AS scope,
           COALESCE(NULLIF(u.model, ''), s.model, 'unknown') AS model,
           {_PROVIDER_SQL_USAGE} AS provider,
           u.cost_usd
    FROM turn_usage u
    LEFT JOIN sessions s ON s.id = u.session_id
    WHERE date(u.ts) >= date('now', ?)

    UNION ALL

    SELECT l.ts,
           s.id AS session_id,
           s.name,
           s.scope,
           s.model,
           {_PROVIDER_SQL} AS provider,
           -- A free status accounts for zero even if no structured row exists.
           CASE WHEN l.content GLOB 'turn ended (* turns, free[ )]*'
                     OR l.content GLOB 'turn ended (* turns, Codex Fast · free[ )]*'
                THEN 0.0
                WHEN INSTR(l.content, '$') > 0
                     AND INSTR({_STATUS_TAIL}, ' turn') > 1
                     AND json_valid({_STATUS_AMOUNT})
                     AND {_STATUS_AMOUNT} NOT GLOB '*[^0-9.]*'
                THEN CAST({_STATUS_AMOUNT} AS REAL) END AS cost_usd
    FROM logs l
    JOIN sessions s ON s.id = l.session_id
    WHERE l.type = 'status'
      AND l.content LIKE '%turn ended%'
      AND date(l.ts) >= date('now', ?)
      AND (
          l.event_id = ''
          OR NOT EXISTS (
              SELECT 1 FROM turn_usage u WHERE u.event_id = l.event_id
          )
      )
      AND (
          l.event_id = ''
          OR l.id = (
              SELECT MIN(l2.id) FROM logs l2 WHERE l2.event_id = l.event_id
                AND l2.event_id <> ''
          )
      )
)
"""


def _hit_pct(comparable: int, cold: int) -> int | None:
    if not comparable:
        return None
    return round((comparable - cold) / comparable * 100)


def _calendar_since(days: int) -> str:
    return f"-{days - 1} days"


def _collector_coverage(
    conn: sqlite3.Connection,
    key: str,
    since: str,
) -> dict:
    row = conn.execute(
        """SELECT value AS started_at,
                  datetime(value) <= datetime('now', 'start of day', ?)
                      AS coverage_complete
           FROM kv
           WHERE key = ?""",
        (since, key),
    ).fetchone()
    return {
        "collector_ready": bool(row and row["started_at"]),
        "collector_started_at": row["started_at"] if row else None,
        "coverage_complete": bool(row and row["coverage_complete"]),
    }


def _observed_rollups(
    conn: sqlite3.Connection, since: str, *, breakdowns: bool
) -> dict[str, list[sqlite3.Row]]:
    # Materialize once within this statement. Keep each ordered aggregation
    # separate so cost sums retain their input order independently of LAG.
    ttl_case, ttl_params = _cache_ttl_case()
    sql = _OBSERVED_TURNS_CTE + f"""
    , daily_cost AS (
        SELECT date(ts) AS day, provider,
               COUNT(*) AS turns,
               COUNT(cost_usd) AS priced_turns,
               ROUND(SUM(cost_usd), 4) AS cost_usd
        FROM observed_turns
        GROUP BY day, provider
        ORDER BY day, provider
    ), turns AS (
        SELECT ts, date(ts) AS day, provider,
               LAG(ts) OVER (
                   PARTITION BY session_id ORDER BY ts
               ) AS prev_ts
        FROM observed_turns
    ), daily_cache AS (
        SELECT day, provider,
               COUNT(*) FILTER (WHERE prev_ts IS NOT NULL) AS comparable,
               COUNT(*) FILTER (
                   WHERE prev_ts IS NOT NULL
                     AND (julianday(ts) - julianday(prev_ts)) * 86400 > {ttl_case}
               ) AS cold
        FROM turns
        GROUP BY day, provider
        ORDER BY day, provider
    )
    SELECT 'cost' AS kind, day, provider, turns, priced_turns, cost_usd,
           NULL AS comparable, NULL AS cold, NULL AS id, NULL AS name,
           NULL AS scope, NULL AS model, NULL AS last_turn
    FROM daily_cost
    UNION ALL
    SELECT 'cache', day, provider, NULL, NULL, NULL,
           comparable, cold, NULL, NULL, NULL, NULL, NULL
    FROM daily_cache
    """
    if breakdowns:
        sql += """
    UNION ALL
    SELECT 'agent', NULL, provider, turns, priced_turns, cost_usd,
           NULL, NULL, id, name, scope, model, last_turn
    FROM (
        SELECT session_id AS id, name, scope, model, provider,
               COUNT(*) AS turns,
               COUNT(cost_usd) AS priced_turns,
               ROUND(SUM(cost_usd), 4) AS cost_usd,
               MAX(ts) AS last_turn
        FROM observed_turns
        GROUP BY session_id, name, scope, model, provider
        ORDER BY cost_usd DESC
    )
    UNION ALL
    SELECT 'model', NULL, provider, turns, priced_turns, cost_usd,
           NULL, NULL, NULL, NULL, NULL, model, NULL
    FROM (
        SELECT model, provider,
               COUNT(*) AS turns,
               COUNT(cost_usd) AS priced_turns,
               ROUND(SUM(cost_usd), 4) AS cost_usd
        FROM observed_turns
        GROUP BY model, provider
        ORDER BY cost_usd DESC
    )
    """
    groups: dict[str, list[sqlite3.Row]] = {"cost": [], "cache": [], "agent": [], "model": []}
    for row in conn.execute(sql, (since, since) + ttl_params):
        groups[row["kind"]].append(row)
    return groups


def _daily_usage(
    conn: sqlite3.Connection, since: str, rollups: dict[str, list[sqlite3.Row]]
) -> list[dict]:
    by_day: dict[str, dict] = {}
    for row in rollups["cost"]:
        day = row["day"]
        provider = row["provider"]
        entry = by_day.setdefault(
            day,
            {
                "day": day,
                "turns": 0,
                "cost_usd": 0.0,
                "priced_turns": 0,
                "unaccounted_turns": 0,
                "cold_starts": 0,
                "cache_hit_pct": None,
                "providers": {},
                "_comparable": 0,
            },
        )
        turns = int(row["turns"] or 0)
        priced_turns = int(row["priced_turns"] or 0)
        unaccounted_turns = turns - priced_turns
        cost = float(row["cost_usd"]) if priced_turns else None
        # Provider ids are runtime ids, so ask the registry instead of branching per
        # provider — a fourth runtime would otherwise inherit Claude's window again.
        policy = cache_policy_for_runtime(provider)
        entry["turns"] += turns
        entry["priced_turns"] += priced_turns
        entry["unaccounted_turns"] += unaccounted_turns
        if cost is not None:
            entry["cost_usd"] += cost
        entry["providers"][provider] = {
            "turns": turns,
            "cost_usd": cost,
            "priced_turns": priced_turns,
            "unaccounted_turns": unaccounted_turns,
            "comparable_turns": 0,
            "cold_starts": 0,
            "cache_hit_pct": None,
            **policy,
        }

    for row in rollups["cache"]:
        entry = by_day.get(row["day"])
        if not entry:
            continue
        provider = row["provider"]
        provider_entry = entry["providers"].get(provider)
        if not provider_entry:
            continue
        comparable = int(row["comparable"] or 0)
        cold = int(row["cold"] or 0)
        provider_entry["comparable_turns"] = comparable
        provider_entry["cold_starts"] = cold
        provider_entry["cache_hit_pct"] = _hit_pct(comparable, cold)
        entry["_comparable"] += comparable
        entry["cold_starts"] += cold

    measurements = _daily_measurements(conn, since)
    result = []
    for entry in by_day.values():
        entry["cost_usd"] = (
            round(entry["cost_usd"], 4) if entry["priced_turns"] else None
        )
        entry["cache_hit_pct"] = _hit_pct(
            entry.pop("_comparable"),
            entry["cold_starts"],
        )
        # Legacy cache_hit_pct remains an interval/TTL estimate. New consumers use
        # explicit names and cannot confuse it with measured token cache reads.
        policies = [value for value in entry["providers"].values()
                    if value["cache_ttl_seconds"] or value["cache_persistent"]]
        entry["estimated_cache_warmth_pct"] = _hit_pct(
            sum(value["comparable_turns"] for value in policies),
            sum(value["cold_starts"] for value in policies),
        )
        entry["normalized_usage"] = {}
        for provider, values in entry["providers"].items():
            measured = measurements.get((entry["day"], provider), [])
            entry["normalized_usage"][provider] = {
                **summarize_usage_measurements(measured, values["turns"]),
                "estimated_cache_warmth_pct": (
                    values["cache_hit_pct"] if values["cache_ttl_seconds"] or values["cache_persistent"]
                    else None
                ),
            }
        result.append(entry)
    return result


_USAGE_FIELDS = ("prompt_total", "fresh_input", "cache_read", "cache_write", "output")


def summarize_usage_measurements(measurements: list[dict], turns: int) -> dict:
    """Only publish complete totals; expose partial observed sums separately."""
    names = _USAGE_FIELDS
    known = [item for item in measurements if item.get("accuracy") in {"reported", "estimated"}
             and all(isinstance(item.get(name), int) for name in names)]
    sums = {name: sum(item[name] for item in known) for name in names}
    complete = bool(turns) and len(known) == turns
    accuracy = ("estimated" if any(item["accuracy"] == "estimated" for item in known)
                else "reported") if complete else "unknown"
    total = sums["prompt_total"]
    return {
        **(sums if complete else dict.fromkeys(names)),
        "cache_read_fraction": sums["cache_read"] / total if complete and total else None,
        "accuracy": accuracy, "measured_turns": len(known),
        "unknown_turns": max(0, turns - len(known)),
        "observed_totals": sums if known else None,
    }


def session_usage(session_id: str, scope: str) -> dict:
    """Summarize scoped events only, across model changes. Never infer usage from session totals."""
    measurements = []
    recorded = estimated = 0
    with _conn() as conn:
        rows = conn.execute(
            """SELECT m.normalized_json
               FROM turn_usage u
               LEFT JOIN turn_usage_measurements m ON m.event_id = u.event_id
               WHERE u.session_id = ? AND u.scope = ?""",
            (session_id, scope),
        )
        for row in rows:
            recorded += 1
            try:
                item = json.loads(row["normalized_json"] or "{}")
            except (TypeError, ValueError, RecursionError):
                continue
            if (not isinstance(item, dict) or item.get("accuracy") not in ("estimated", "reported")
                    or not all(type(item.get(k)) is int and 0 <= item[k] < 2**63 for k in _USAGE_FIELDS)
                    or item["prompt_total"] != item["fresh_input"] + item["cache_read"] + item["cache_write"]):
                continue
            if item["accuracy"] == "estimated":
                # ACP can estimate output from text alone, without any prompt observation.
                if not item["prompt_total"]:
                    continue
                estimated += 1
            measurements.append(item)
    return {
        "recorded_turns": recorded,
        "reported_turns": len(measurements) - estimated,
        "estimated_turns": estimated,
        **summarize_usage_measurements(measurements, recorded),
    }


def _daily_measurements(conn: sqlite3.Connection, since: str) -> dict:
    rows = conn.execute(
        f"""SELECT date(u.ts) AS day, {_PROVIDER_SQL_USAGE} AS provider,
                   u.runtime, u.input_tokens, u.output_tokens,
                   u.cache_read_tokens, u.cache_create_tokens, m.normalized_json
            FROM turn_usage u
            LEFT JOIN turn_usage_measurements m ON m.event_id=u.event_id
            WHERE date(u.ts) >= date('now', ?)""", (since,),
    ).fetchall()
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        if row["normalized_json"]:
            measurement = json.loads(row["normalized_json"])
        elif any(row[name] for name in ("input_tokens", "output_tokens", "cache_read_tokens",
                                        "cache_create_tokens")):
            measurement = usage_for_runtime(
                row["provider"], input_tokens=row["input_tokens"], output_tokens=row["output_tokens"],
                cache_read_tokens=row["cache_read_tokens"], cache_create_tokens=row["cache_create_tokens"],
            ).derived()
        else:
            measurement = AggregateUsage.normalized(accuracy="unknown").derived()
        grouped.setdefault((row["day"], row["provider"]), []).append(measurement)
    return grouped


def _claude_history_comparison(conn: sqlite3.Connection, since: str) -> list[dict]:
    metrics = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    history = conn.execute(
        """SELECT day, project, COUNT(*) AS message_count,
                  SUM(input_tokens) AS input_tokens,
                  SUM(output_tokens) AS output_tokens,
                  SUM(cache_read_tokens) AS cache_read_tokens,
                  SUM(cache_write_tokens) AS cache_write_tokens
           FROM claude_history_usage_messages
           WHERE day >= date('now', ?)
           GROUP BY day, project""",
        (since,),
    ).fetchall()
    accounted = conn.execute(
        """SELECT date(u.ts) AS day,
                  COALESCE(NULLIF(s.cwd, ''), NULLIF(u.scope, ''), '(unknown)') AS project,
                  COUNT(*) AS message_count,
                  SUM(u.input_tokens) AS input_tokens,
                  SUM(u.output_tokens) AS output_tokens,
                  SUM(u.cache_read_tokens) AS cache_read_tokens,
                  SUM(u.cache_create_tokens) AS cache_write_tokens
           FROM turn_usage u LEFT JOIN sessions s ON s.id = u.session_id
           WHERE u.runtime = 'claude' AND date(u.ts) >= date('now', ?)
           GROUP BY day, project""",
        (since,),
    ).fetchall()
    combined = {}
    for source, rows in (("claude_history", history), ("orchestra", accounted)):
        for row in rows:
            item = combined.setdefault((row["day"], row["project"]), {
                "day": row["day"], "project": row["project"],
                "claude_history": {}, "orchestra": {}, "difference": {},
            })
            item[source] = {
                "message_count": int(row["message_count"] or 0),
                **{name: int(row[name] or 0) for name in metrics},
            }
    for item in combined.values():
        for source in ("claude_history", "orchestra"):
            if not item[source]:
                item[source] = {"message_count": 0, **{name: 0 for name in metrics}}
        item["difference"] = {
            name: item["claude_history"][name] - item["orchestra"][name]
            for name in metrics
        }
        item["difference"]["message_count"] = (
            item["claude_history"]["message_count"] - item["orchestra"]["message_count"]
        )
    return sorted(combined.values(), key=lambda item: (item["day"], item["project"]))


def daily_usage(days: int = 30, conn: sqlite3.Connection | None = None) -> list[dict]:
    """Return legacy daily totals plus provider-aware cache details."""
    days = max(1, min(int(days), 9999))
    since = _calendar_since(days)
    with nullcontext(conn) if conn is not None else _conn() as connection:
        rollups = _observed_rollups(connection, since, breakdowns=False)
        return _daily_usage(connection, since, rollups)


def _provider_rollup(daily: list[dict]) -> dict:
    providers: dict[str, dict] = {}
    for day in daily:
        for provider, values in day["providers"].items():
            item = providers.setdefault(
                provider,
                {
                    "turns": 0,
                    "cost_usd": 0.0,
                    "priced_turns": 0,
                    "unaccounted_turns": 0,
                    "comparable_turns": 0,
                    "cold_starts": 0,
                    "cache_hit_pct": None,
                    "cache_ttl_seconds": values["cache_ttl_seconds"],
                    "cache_ttl_approximate": values["cache_ttl_approximate"],
                    "cache_persistent": values["cache_persistent"],
                },
            )
            item["turns"] += values["turns"]
            item["priced_turns"] += values["priced_turns"]
            item["unaccounted_turns"] += values["unaccounted_turns"]
            if values["cost_usd"] is not None:
                item["cost_usd"] += values["cost_usd"]
            item["comparable_turns"] += values["comparable_turns"]
            item["cold_starts"] += values["cold_starts"]
    for item in providers.values():
        item["cost_usd"] = (
            round(item["cost_usd"], 4) if item["priced_turns"] else None
        )
        item["cache_hit_pct"] = _hit_pct(
            item["comparable_turns"],
            item["cold_starts"],
        )
    return providers


def _duration_basis(values: list[str]) -> str:
    kinds = set(values)
    return next(iter(kinds)) if len(kinds) == 1 else "mixed"


def _speed_summary(model: str, runtime: str, turns: list[dict]) -> dict:
    return {
        "model": model,
        "runtime": runtime,
        "median_tokens_per_second": round(median(row["speed"] for row in turns), 2),
        "samples": len(turns),
        "duration_basis": _duration_basis([row["basis"] for row in turns]),
        "last_turn_at": max(row["ts"] for row in turns).isoformat(),
        "estimated_output_samples": sum(row["estimated"] for row in turns),
    }


def _model_speed_analytics(
    conn: sqlite3.Connection,
    *,
    days: int,
    now: datetime,
) -> dict:
    now = (
        now.replace(tzinfo=timezone.utc)
        if now.tzinfo is None
        else now.astimezone(timezone.utc)
    )
    since = now - timedelta(days=days)
    # Bound the indexed string scan by calendar dates, allowing UTC offsets
    # and both SQLite space-form and ISO timestamps. Compare instants below.
    rows = conn.execute(
        """SELECT u.model, u.runtime, u.ts, u.output_tokens, u.api_duration_ms,
                  u.duration_basis, u.turn_duration_ms, m.normalized_json
             FROM turn_usage u
             LEFT JOIN turn_usage_measurements m ON m.event_id = u.event_id
            WHERE u.ts >= ? AND u.ts < ? AND u.ok = 1 AND u.output_tokens > 0
              AND COALESCE(u.duration_basis, '') <> 'incomplete'
              AND (u.api_duration_ms > 0 OR u.turn_duration_ms > 0)""",
        ((since.date() - timedelta(days=1)).isoformat(), (now.date() + timedelta(days=2)).isoformat()),
    )
    turns = []
    for row in rows:
        try:
            ts = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
            ts = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            continue
        if not since <= ts <= now:
            continue
        measurement = json.loads(row["normalized_json"] or "{}")
        # Cache coverage is independent of the output numerator.
        if measurement.get("output_complete") is False:
            continue
        if (measurement.get("accuracy") == "unknown" and not measurement.get("output_complete")
                and measurement.get("output") is None):
            continue
        if (row["api_duration_ms"] or 0) > 0:
            duration_ms = row["api_duration_ms"]
            basis = "model_estimate" if row["duration_basis"] == "model_estimate" else "api"
        else:
            duration_ms = row["turn_duration_ms"]
            basis = "turn"
        turns.append({
            "model": str(row["model"] or "unknown"),
            "runtime": str(row["runtime"] or "unknown"),
            "ts": ts,
            "speed": int(row["output_tokens"]) * 1000.0 / duration_ms,
            "basis": basis,
            "estimated": measurement.get("accuracy") == "estimated",
        })

    def current(cutoff: datetime) -> list[dict]:
        grouped: dict[tuple[str, str], list[dict]] = {}
        for turn in turns:
            if turn["ts"] >= cutoff:
                grouped.setdefault((turn["runtime"], turn["model"]), []).append(turn)
        return [
            _speed_summary(model, runtime, entries)
            for (runtime, model), entries in sorted(grouped.items())
        ]

    bucket_seconds = 3600 if days <= 30 else 86400
    buckets: dict[tuple[int, str, str], list[dict]] = {}
    for turn in turns:
        bucket = int(turn["ts"].timestamp()) // bucket_seconds * bucket_seconds
        buckets.setdefault((bucket, turn["runtime"], turn["model"]), []).append(turn)

    series = []
    for (bucket, runtime, model), entries in sorted(buckets.items()):
        point = _speed_summary(model, runtime, entries)
        point["bucket"] = datetime.fromtimestamp(bucket, timezone.utc).isoformat()
        series.append(point)
    return {
        "current": {
            "last_hour": current(now - timedelta(hours=1)),
            "last_day": current(now - timedelta(days=1)),
        },
        "series": series,
        "bucket_seconds": bucket_seconds,
    }


def _agent_rows(rows: list[sqlite3.Row]) -> list[dict]:
    agents = []
    comparable_costs = []
    for row in rows:
        turns = int(row["turns"] or 0)
        priced_turns = int(row["priced_turns"] or 0)
        unaccounted_turns = turns - priced_turns
        cost = float(row["cost_usd"]) if priced_turns else None
        cost_per_priced_turn = (
            round(cost / priced_turns, 4) if priced_turns else None
        )
        cost_per_turn = (
            cost_per_priced_turn if turns and not unaccounted_turns else None
        )
        if priced_turns >= 2:
            comparable_costs.append(cost_per_priced_turn)
        agents.append(
            {
                "id": row["id"],
                "name": row["name"],
                "scope": row["scope"],
                "model": row["model"],
                "provider": row["provider"],
                "turns": turns,
                "cost_usd": cost,
                "priced_turns": priced_turns,
                "unaccounted_turns": unaccounted_turns,
                "cost_per_turn": cost_per_turn,
                "cost_per_priced_turn": cost_per_priced_turn,
                "last_turn": row["last_turn"],
                "anomaly": False,
            }
        )
    fleet_median = median(comparable_costs) if comparable_costs else None
    if fleet_median is not None:
        for agent in agents:
            agent["anomaly"] = (
                agent["priced_turns"] >= 2
                and agent["cost_per_priced_turn"] >= 4 * fleet_median
            )
    return agents


def _model_rows(rows: list[sqlite3.Row]) -> list[dict]:
    total = sum(
        float(row["cost_usd"])
        for row in rows
        if int(row["priced_turns"] or 0)
    )
    models = []
    for row in rows:
        turns = int(row["turns"] or 0)
        priced_turns = int(row["priced_turns"] or 0)
        cost = float(row["cost_usd"]) if priced_turns else None
        models.append({
            "model": row["model"],
            "provider": row["provider"],
            "turns": turns,
            "priced_turns": priced_turns,
            "unaccounted_turns": turns - priced_turns,
            "cost_usd": cost,
            "cost_share_pct": (
                round(cost / total * 100, 1)
                if cost is not None and total else
                0.0 if cost is not None else None
            ),
        })
    return models


def _task_summary(conn: sqlite3.Connection, since: str) -> dict:
    completed = conn.execute(
        """SELECT COUNT(*) FROM tm_tasks
           WHERE status IN ('done', 'paid')
             AND date(completed_at) >= date('now', ?)""",
        (since,),
    ).fetchone()[0]
    linked = conn.execute(
        """
        WITH linked_tasks AS (
            SELECT t.id,
                   t.created_at,
                   SUM(u.cost_usd) AS cost_usd,
                   COUNT(*) AS turns,
                   COUNT(u.cost_usd) AS priced_turns,
                   datetime(t.created_at) >= datetime((
                       SELECT value FROM kv
                       WHERE key = 'turn_usage_collector_started_at'
                   )) AS fully_observed
            FROM tm_tasks t
            JOIN tm_projects p ON p.id = t.project_id
            JOIN turn_usage u
              ON u.scope = p.scope
             AND u.task_id = (CASE WHEN t.ref_prefix='' THEN '' ELSE t.ref_prefix || '-' END || CAST(t.par_number AS TEXT))
            WHERE t.status IN ('done', 'paid')
              AND date(t.completed_at) >= date('now', ?)
            GROUP BY t.id
        )
        SELECT COUNT(*) AS linked,
               COUNT(*) FILTER (WHERE fully_observed) AS fully_observed,
               COUNT(*) FILTER (
                   WHERE fully_observed AND turns = priced_turns
               ) AS fully_costed,
               SUM(cost_usd) AS cost_usd,
               COALESCE(SUM(turns), 0) AS turns,
               COALESCE(SUM(priced_turns), 0) AS priced_turns
        FROM linked_tasks
        """,
        (since,),
    ).fetchone()
    linked_count = int(linked["linked"] or 0)
    fully_observed = int(linked["fully_observed"] or 0)
    fully_costed = int(linked["fully_costed"] or 0)
    linked_turns = int(linked["turns"] or 0)
    linked_priced_turns = int(linked["priced_turns"] or 0)
    linked_unaccounted_turns = linked_turns - linked_priced_turns
    linked_cost = (
        float(linked["cost_usd"]) if linked_priced_turns else None
    )
    coverage_complete = fully_costed == linked_count
    return {
        "completed_tasks": int(completed or 0),
        "linked_completed_tasks": linked_count,
        "fully_observed_linked_tasks": fully_observed,
        "fully_costed_linked_tasks": fully_costed,
        "linked_priced_turns": linked_priced_turns,
        "linked_unaccounted_turns": linked_unaccounted_turns,
        "task_cost_coverage_complete": coverage_complete,
        "linked_task_cost_usd": (
            round(linked_cost or 0.0, 4) if coverage_complete else None
        ),
        "cost_per_linked_task": (
            round((linked_cost or 0.0) / linked_count, 4)
            if linked_count and coverage_complete else None
        ),
    }


def _lifetime_summary(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """SELECT COUNT(*) AS agents,
                  COUNT(*) FILTER (
                      WHERE status IN ('running', 'starting')
                  ) AS active_agents,
                  COALESCE(SUM(cost_usd), 0) AS cost_usd,
                  COALESCE(SUM(total_turns), 0) AS turns,
                  COALESCE(SUM(total_tool_calls), 0) AS tool_calls
           FROM sessions"""
    ).fetchone()
    return {
        "agents": int(row["agents"] or 0),
        "active_agents": int(row["active_agents"] or 0),
        "cost_usd": round(float(row["cost_usd"] or 0), 4),
        "turns": int(row["turns"] or 0),
        "tool_calls": int(row["tool_calls"] or 0),
    }


def _subagent_buckets(conn: sqlite3.Connection, since: str) -> tuple[dict, dict]:
    """Split the `subagents` table by entity, not by event name.

    The table mixes background Bash tasks (task_type=local_bash) with real
    delegated subagents (local_agent for Claude, codex for Codex). They arrive
    on the same `subagent_start` event, so counting rows overstated delegation
    ~390x on the live DB. Rows with an unknown task_type are reported as
    `unclassified` rather than assumed to be either.
    """
    rows = conn.execute(
        """SELECT task_type, status, COUNT(*) AS count
           FROM subagents
           WHERE date(started_at) >= date('now', ?)
           GROUP BY task_type, status""",
        (since,),
    ).fetchall()

    def _empty() -> dict:
        return {"completed": 0, "failed": 0, "running": 0, "stopped": 0,
                "unclassified": 0, "total": 0}

    subagents, background = _empty(), _empty()
    for row in rows:
        count = int(row["count"] or 0)
        bucket = background if row["task_type"] == "local_bash" else subagents
        if row["task_type"] not in ("local_bash", "local_agent", "codex"):
            bucket["unclassified"] += count
        elif row["status"] in bucket:
            bucket[row["status"]] += count
        bucket["total"] += count
    return subagents, background


def _reliability(conn: sqlite3.Connection, since: str, tasks: dict) -> dict:
    subagents, background_tasks = _subagent_buckets(conn, since)

    voice = conn.execute(
        """SELECT COUNT(*) AS entries,
                  COALESCE(SUM(duration_sec), 0) AS duration_sec,
                  COALESCE(SUM(cost_usd), 0) AS cost_usd
           FROM voice_costs
           WHERE date(ts) >= date('now', ?)""",
        (since,),
    ).fetchone()
    tool_error_rows = conn.execute(
        """SELECT e.runtime, e.tool_name, COUNT(*) AS error_count,
                  MAX(e.ts) AS last_seen,
                  (
                      SELECT recent.error_text
                      FROM tool_errors recent
                      WHERE recent.runtime = e.runtime
                        AND recent.tool_name = e.tool_name
                        AND date(recent.ts) >= date('now', ?)
                      ORDER BY recent.ts DESC, recent.id DESC
                      LIMIT 1
                  ) AS last_error
           FROM tool_errors e
           WHERE date(e.ts) >= date('now', ?)
           GROUP BY e.runtime, e.tool_name
           ORDER BY error_count DESC, e.tool_name ASC""",
        (since, since),
    ).fetchall()
    tool_error_count = conn.execute(
        """SELECT COUNT(*) FROM tool_errors
           WHERE date(ts) >= date('now', ?)""",
        (since,),
    ).fetchone()[0]
    turn_usage = conn.execute(
        """SELECT COUNT(*) AS recorded_rows,
                  COUNT(cost_usd) AS priced_rows,
                  COUNT(*) - COUNT(cost_usd) AS unaccounted_rows,
                  MIN(ts) AS observed_from
           FROM turn_usage
           WHERE date(ts) >= date('now', ?)""",
        (since,),
    ).fetchone()
    tool_error_coverage = _collector_coverage(
        conn,
        "tool_error_collector_started_at",
        since,
    )
    turn_usage_coverage = _collector_coverage(
        conn,
        "turn_usage_collector_started_at",
        since,
    )
    return {
        "subagents": subagents,
        "background_tasks": background_tasks,
        "voice": {
            "entries": int(voice["entries"] or 0),
            "duration_sec": round(float(voice["duration_sec"] or 0), 1),
            "cost_usd": round(float(voice["cost_usd"] or 0), 4),
        },
        "task_linkage": {
            "linked": tasks["linked_completed_tasks"],
            "total": tasks["completed_tasks"],
        },
        "tool_errors": {
            **tool_error_coverage,
            "recorded_rows": int(tool_error_count or 0),
            "items": [
                {
                    "runtime": row["runtime"],
                    "tool_name": row["tool_name"],
                    "count": int(row["error_count"] or 0),
                    "last_error": row["last_error"],
                    "last_seen": row["last_seen"],
                }
                for row in tool_error_rows
            ],
        },
        "turn_usage": {
            **turn_usage_coverage,
            "recorded_rows": int(turn_usage["recorded_rows"] or 0),
            "priced_rows": int(turn_usage["priced_rows"] or 0),
            "unaccounted_rows": int(turn_usage["unaccounted_rows"] or 0),
            "observed_from": turn_usage["observed_from"],
            "historical_rows_unknown": not turn_usage_coverage[
                "coverage_complete"
            ],
        },
    }


def _retention(
    conn: sqlite3.Connection,
    since: str,
    days: int,
    now: datetime,
) -> dict:
    retained = conn.execute(
        """SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts
           FROM logs
           WHERE type = 'status' AND content LIKE '%turn ended%'"""
    ).fetchone()
    observed = conn.execute(
        """SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts
           FROM logs
           WHERE type = 'status'
             AND content LIKE '%turn ended%'
             AND date(ts) >= date('now', ?)""",
        (since,),
    ).fetchone()
    requested_from = (now - timedelta(days=days - 1)).date()
    retained_from = retained["first_ts"]
    complete = bool(
        retained_from
        and datetime.fromisoformat(retained_from).date() <= requested_from
    )
    return {
        "requested_from": requested_from.isoformat(),
        "observed_from": observed["first_ts"],
        "observed_to": observed["last_ts"],
        "retained_from": retained_from,
        "complete": complete,
    }


def build_usage_analytics(
    days: int = 7,
    capacity: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Build one coherent analytics snapshot inside a SQLite read transaction."""
    days = max(1, min(int(days), 9999))
    since = _calendar_since(days)
    now = now or datetime.now(timezone.utc)
    with _conn() as conn:
        conn.execute("BEGIN")
        try:
            rollups = _observed_rollups(conn, since, breakdowns=True)
            daily = _daily_usage(conn, since, rollups)
            claude_history_comparison = _claude_history_comparison(conn, since)
            providers = _provider_rollup(daily)
            agents = _agent_rows(rollups["agent"])
            models = _model_rows(rollups["model"])
            model_speeds = _model_speed_analytics(conn, days=days, now=now)
            tasks = _task_summary(conn, since)
            lifetime = _lifetime_summary(conn)
            reliability = _reliability(conn, since, tasks)
            period = _retention(conn, since, days, now)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    agent_turns = sum(provider["turns"] for provider in providers.values())
    priced_turns = sum(
        provider["priced_turns"] for provider in providers.values()
    )
    unaccounted_turns = agent_turns - priced_turns
    observed_cost = (
        round(
            sum(
                provider["cost_usd"]
                for provider in providers.values()
                if provider["cost_usd"] is not None
            ),
            4,
        )
        if priced_turns else None if agent_turns else 0.0
    )
    return {
        "generated_at": now.isoformat(),
        "period": {"days": days, **period},
        "capacity": capacity or {},
        "summary": {
            "observed_cost_usd": observed_cost,
            "agent_turns": agent_turns,
            "priced_turns": priced_turns,
            "unaccounted_turns": unaccounted_turns,
            **tasks,
            "lifetime": lifetime,
        },
        "providers": providers,
        "daily": daily,
        "claude_history_comparison": claude_history_comparison,
        "agents": agents,
        "models": models,
        "model_speeds": model_speeds,
        "reliability": reliability,
    }
