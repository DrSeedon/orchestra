"""Prefix cache diagnostics use comparable requests without changing turn accounting."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.backend_codex import CodexBackend
from app.backend_hub import HubBackend
from app.session_turns import TurnManager


def manager(runtime):
    return TurnManager(SimpleNamespace(
        name="worker", backend_type=runtime, model="model", _turn_start=None, _log=Mock(),
    ))


def hub_turn(prompt, cached, context):
    return HubBackend("hub-gpt-6.2-sol", ".")._turn_end(True, "end_turn", "", {
        "input_tokens": prompt, "cache_read_tokens": cached, "output_tokens": 400,
        "accuracy": "reported", "context_used_tokens": context, "context_max_tokens": 400_000,
    })


def test_hub_multi_step_sum_never_becomes_a_request_baseline():
    turns = manager("hub")
    many = hub_turn(1_200_000, 1_180_000, 100_000)
    single = hub_turn(100_000, 97_000, 100_000)
    for event in (many, single):
        before = deepcopy(event)
        turns._observe_prefix_cache(event)
        assert before == event
        assert event.metadata["num_turns"] == 1
    turns.s._log.assert_not_called()
    assert many.usage.aggregate.cache_read_tokens == 1_180_000
    assert many.metadata["normalized_usage"]["fresh_input"] == 20_000
    assert many.metadata["cache_hit"] == 98.33

    # A real drop still emits the raw session diagnostic without prefix drift.
    turns._observe_prefix_cache(hub_turn(100_100, 0, 100_500))
    turns.s._log.assert_called_once()
    kind, payload = turns.s._log.call_args.args
    assert kind == "cache_bust_detected"
    notice = json.loads(payload)
    assert (notice["prev_cache_read"], notice["curr_cache_read"]) == (97_000, 0)
    assert notice["changed_fields"] == []


@pytest.mark.parametrize("changes", [
    {"context_known": False}, {"context_tokens": None}, {"context_tokens": True},
    {"context_tokens": 45_000}, {"context_tokens": 60_000},
    {"model_calls": 2}, {"model_calls": True}, {"ok": False},
    {"normalized_usage": {"accuracy": "estimated", "cache_read": 0}},
    {"normalized_usage": {"accuracy": "unknown", "cache_read": 0}},
    {"normalized_usage": {"accuracy": "reported", "cache_read": None}},
    {"normalized_usage": {"accuracy": "reported", "cache_read": -1}},
    {"normalized_usage": {"accuracy": "reported", "cache_read": False}},
    {"normalized_usage": {"accuracy": "reported", "cache_read": 90_000}},
    {"normalized_usage": "invalid"},
])
def test_unusable_sample_breaks_adjacency(changes):
    turns = manager("hub")
    invalid = hub_turn(50_000, 0, 50_000)
    invalid.metadata.update(changes)
    for event in (hub_turn(50_000, 45_000, 50_000), invalid, hub_turn(50_000, 0, 50_000)):
        turns._observe_prefix_cache(event)
    turns.s._log.assert_not_called()


def codex_turn(tmp_path, cached, *, final_update=None, turn_id="turn", single=False):
    backend = CodexBackend(model="gpt-5.6-sol", cwd=str(tmp_path))
    backend._active_turn_id = turn_id
    # Even a cold last request can follow several hot ones in the same turn.
    last = {"inputTokens": 50_000, "cachedInputTokens": cached}
    total = {**last, "outputTokens": 200}
    if not single:
        total.update(inputTokens=250_000, cachedInputTokens=160_000 + cached)
    for sample in [last] + ([] if final_update is None else [final_update]):
        backend._record_token_usage({"turnId": turn_id, "tokenUsage": {"total": total, "last": sample}})
    return backend._turn_completed({"id": "turn", "status": "completed"})[-1]


def test_codex_compares_reported_last_calls_while_preserving_billed_sums(tmp_path):
    turns = manager("codex")
    warm = codex_turn(tmp_path, 40_000)
    cold = codex_turn(tmp_path, 0)
    turns._observe_prefix_cache(warm)
    turns._observe_prefix_cache(codex_turn(tmp_path, 40_000, single=True))
    turns.s._log.assert_not_called()
    turns._observe_prefix_cache(cold)
    assert cold.metadata["cache_read"] == cold.usage.aggregate.cache_read_tokens == 160_000
    assert cold.metadata["cache_hit"] == 64
    turns.s._log.assert_called_once()
    notice = json.loads(turns.s._log.call_args.args[1])
    assert (notice["prev_cache_read"], notice["curr_cache_read"]) == (40_000, 0)


@pytest.mark.parametrize("update, turn_id", [
    ({}, "turn"), ({"inputTokens": 50_000}, "turn"),
    ({"inputTokens": 50_000, "cachedInputTokens": False}, "turn"),
    ({"inputTokens": 50_000, "cachedInputTokens": -1}, "turn"),
    ({"inputTokens": 50_000, "cachedInputTokens": "0"}, "turn"),
    ({"inputTokens": 50_000, "cachedInputTokens": "invalid"}, "turn"),
    ({"inputTokens": 100_000, "cachedInputTokens": 0}, "turn"),
    (None, "older"), (None, None),
])
def test_codex_partial_or_stale_last_call_is_not_a_zero(tmp_path, update, turn_id):
    turns = manager("codex")
    turns._observe_prefix_cache(codex_turn(tmp_path, 45_000))
    turns._observe_prefix_cache(codex_turn(tmp_path, 0, final_update=update, turn_id=turn_id, single=True))
    turns._observe_prefix_cache(codex_turn(tmp_path, 0, single=True))
    turns.s._log.assert_not_called()


def test_cache_telemetry_is_log_only_on_replay_and_live_stream():
    subprocess.run(["node", Path(__file__).with_name("cache_bust_chat.cjs")], check=True, timeout=10)
