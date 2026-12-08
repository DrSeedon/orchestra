"""Read only the main-agent per-turn counters bound to requested T3 runs."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path


_FIELDS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_read_tokens": "cachedInputTokens",
    "cache_create_tokens": "cacheCreationTokens",
    "reasoning_tokens": "reasoningTokens",
}


def validated_context(used, maximum) -> dict:
    if type(used) is int and type(maximum) is int and 0 < used <= maximum < 2**63:
        return {"context_used_tokens": used, "context_max_tokens": maximum}
    return {}


def read_turn_usage(path: Path, thread_id: str, run_ids: list[str]) -> dict | None:
    if not run_ids or len(run_ids) > 16 or len(run_ids) != len(set(run_ids)):
        return None
    placeholders = ",".join("?" for _ in run_ids)
    # The attempt binds the root turn to the run. Its provider_turn_id is
    # nullable in T3, so use the inverse relation and verify both identities.
    query = f"""
        SELECT r.run_id, a.attempt_id, a.attempt_ordinal, t.status, t.payload_json, p.provider
        FROM orchestration_v2_projection_runs r
        JOIN orchestration_v2_projection_run_attempts a
          ON a.run_id=r.run_id AND a.thread_id=r.thread_id
        LEFT JOIN orchestration_v2_projection_provider_turns t
          ON t.run_attempt_id=a.attempt_id AND t.thread_id=a.thread_id
          AND t.provider_thread_id=a.provider_thread_id AND t.node_id=a.root_node_id
          AND (a.provider_turn_id IS NULL OR a.provider_turn_id=t.provider_turn_id)
        LEFT JOIN orchestration_v2_projection_provider_threads p
          ON p.provider_thread_id=t.provider_thread_id AND p.thread_id=t.thread_id
          AND p.provider=a.provider
        WHERE r.thread_id=? AND r.run_id IN ({placeholders}) AND r.completed_at IS NOT NULL
          AND r.status IN ('completed','failed','cancelled','interrupted','rolled_back')
    """
    totals = dict.fromkeys(_FIELDS, 0)
    seen = set()
    attempts = set()
    positions = set()
    last_context = {}
    last_position = (-1, -1)
    run_order = {run_id: order for order, run_id in enumerate(run_ids)}
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db:
        for run_id, attempt_id, ordinal, status, payload, provider in db.execute(query, (thread_id, *run_ids)):
            position = (run_order[run_id], ordinal)
            if (provider is None or attempt_id in attempts or type(ordinal) is not int
                    or ordinal < 0 or position in positions):
                return None
            attempts.add(attempt_id)
            positions.add(position)
            if status not in {"completed", "failed", "cancelled", "interrupted", "rolled_back"}:
                return None
            # turnTokenUsage is already a per-native-turn delta. tokenUsage is
            # a context snapshot and cannot be used for turn accounting.
            turn = json.loads(payload)
            usage = turn.get("turnTokenUsage") or {}
            if usage.get("usageScope") != "main_agent" or usage.get("usageStatus") != "complete":
                return None
            for key, wire_key in _FIELDS.items():
                value = usage.get(wire_key)
                if type(value) is not int or value < 0:
                    return None
                totals[key] += value
                if totals[key] >= 2**63:
                    return None
            seen.add(run_id)
            if position > last_position:
                last_position = position
                context = turn.get("tokenUsage")
                last_context = validated_context(context.get("usedTokens"), context.get("maxTokens")) if (
                    isinstance(context, dict) and provider == "codex"
                ) else {}
    if seen != set(run_ids):
        return None
    if totals["cache_read_tokens"] + totals["cache_create_tokens"] > totals["input_tokens"]:
        return None
    return {**totals, **last_context, "accuracy": "reported", "cost_usd": 0.0}


if __name__ == "__main__":
    import os
    import signal
    import sys

    signal.alarm(2)
    try:
        base_dir = (os.environ.get("T3_VPS_STATE_DIR") or os.environ.get("T3CODE_BASE_DIR") or "").strip()
        db_path = (Path(base_dir) / "userdata/statev2.sqlite") if base_dir else (Path.home() / ".t3/userdata/statev2.sqlite")
        usage = read_turn_usage(db_path, sys.argv[1], sys.argv[2:])
    except Exception:
        # Never send SQLite diagnostics or payloads across the broker boundary.
        usage = None
    print(json.dumps(usage))
