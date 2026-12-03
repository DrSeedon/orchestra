import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import backend_hub
from app.hub_turn_usage import read_turn_usage


@pytest.fixture
def projection(tmp_path):
    path = tmp_path / "statev2.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE orchestration_v2_projection_runs
                (run_id, thread_id, completed_at, status);
            CREATE TABLE orchestration_v2_projection_run_attempts
                (run_id, thread_id, attempt_id, provider_thread_id, root_node_id, provider_turn_id, provider, attempt_ordinal);
            CREATE TABLE orchestration_v2_projection_provider_turns
                (run_attempt_id, thread_id, provider_thread_id, node_id, provider_turn_id, status, payload_json);
            CREATE TABLE orchestration_v2_projection_provider_threads
                (provider_thread_id, thread_id, provider);
        """)
        db.executemany("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?)", [
            ("native", "thread", "codex"), ("foreign", "other", "codex"),
        ])
        for thread, run, attempt, native, node, count, status in (
            ("thread", "first", "a", "native", "root", 50, "complete"),
            ("thread", "next", "b", "native", "root", 70, "complete"),
            ("other", "next", "b", "foreign", "root", 999, "complete"),
            ("thread", "partial", "p", "native", "root", 999, "partial"),
            ("thread", "active", "q", "native", "root", 999, "complete"),
        ):
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?)", (
                run, thread, None if run == "active" else "finished", "completed",
            ))
            db.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?,?,?,?)", (
                run, thread, attempt, native, node, None, "codex", 0,
            ))
            payload = json.dumps({
                "tokenUsage": {"inputTokens": 1_000_000},
                "turnTokenUsage": {
                    "usageScope": "main_agent", "usageStatus": status,
                    "inputTokens": count, "cachedInputTokens": 30, "cacheCreationTokens": 5,
                    "outputTokens": 20, "reasoningTokens": 12,
                },
            })
            turns = [(attempt, thread, native, node, "turn", "completed", payload)]
            if run == "next":
                turns.append((attempt, thread, native, "child", "child-turn", "completed", payload))
            db.executemany("INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?,?,?)", turns)
    return path


def test_hub_usage_reads_exact_run_deltas(projection):
    first = read_turn_usage(projection, "thread", ["first"])
    next_turn = read_turn_usage(projection, "thread", ["next"])
    combined = read_turn_usage(projection, "thread", ["first", "next"])
    assert first["input_tokens"] == 50
    assert next_turn == {
        "input_tokens": 70, "cache_read_tokens": 30, "cache_create_tokens": 5,
        "output_tokens": 20, "reasoning_tokens": 12, "accuracy": "reported", "cost_usd": 0,
    }
    assert combined["input_tokens"] == 120
    assert combined["reasoning_tokens"] == 24
    assert read_turn_usage(projection, "other", ["first"]) is None
    assert read_turn_usage(projection, "thread", ["next", "next"]) is None


@pytest.mark.parametrize("run", ["partial", "active", "missing"])
def test_hub_usage_rejects_partial_nonterminal_or_absent_data(projection, run):
    assert read_turn_usage(projection, "thread", [run]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["valid", "malformed", "timeout", "error"])
async def test_hub_turn_delivery_survives_telemetry_transport(result):
    async def ssh_run(command, *, timeout):
        assert timeout < 3
        assert command.endswith(" thread first next")
        if result == "timeout":
            await asyncio.sleep(10)
        if result == "error":
            raise OSError("SSH unavailable")
        if result == "malformed":
            return b"invalid"
        return json.dumps({
            "input_tokens": 95, "cache_read_tokens": 30, "cache_create_tokens": 5,
            "output_tokens": 20, "reasoning_tokens": 7, "accuracy": "reported", "cost_usd": 14,
        }).encode()

    async def run_turn(message):
        backend._usage_thread_id = "thread"
        backend._usage_runs.extend(("first", "next"))
        yield backend_hub.AgentEvent("text", message)

    backend = backend_hub.HubBackend("hub-gpt-6.2-sol", ".")
    backend._ssh = SimpleNamespace(run=AsyncMock(side_effect=ssh_run))
    backend._turn_active = True
    backend._pending = "synthetic reply"
    backend._run_turn = run_turn
    started = time.monotonic()
    reply, end = [event async for event in backend.events()]
    assert time.monotonic() - started < 3
    assert reply.content == "synthetic reply"
    assert end.metadata["ok"] is True
    assert end.metadata["cost_usd"] == 0
    assert backend._ssh.run.await_count == 1
    if result == "valid":
        assert end.metadata["accuracy"] == "reported"
        assert end.metadata["reasoning_tokens"] == 7
        assert end.metadata["fresh_input"] == 60
    else:
        assert end.metadata["accuracy"] == "unknown"
        assert end.metadata["reasoning_tokens"] is None


def test_hub_usage_requires_all_attempts_including_missing_root(projection):
    with sqlite3.connect(projection) as db:
        db.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?,?,?,?)",
            ("first", "thread", "orphan", "native", "root", None, "codex", 1),
        )
    assert read_turn_usage(projection, "thread", ["first"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("final_context", [{"usedTokens": 370, "maxTokens": 1024}, {"usedTokens": True, "maxTokens": 1024}])
async def test_hub_context_comes_from_final_linked_root_turn(projection, final_context):
    from app.hub_workspace import read_hub_turn_usage

    with sqlite3.connect(projection) as db:
        table = "orchestration_v2_projection_provider_turns"
        first, final = [json.loads(db.execute(
            f"SELECT payload_json FROM {table} WHERE thread_id='thread' AND run_attempt_id=? AND node_id='root'",
            (attempt,),
        ).fetchone()[0]) for attempt in ("a", "b")]
        first["tokenUsage"] = {"usedTokens": 50, "maxTokens": 1024}
        final["tokenUsage"] = final_context
        db.execute(f"UPDATE {table} SET payload_json=? WHERE thread_id='thread' AND run_attempt_id='a'",
                   (json.dumps(first),))
        db.execute(f"UPDATE {table} SET payload_json=? WHERE thread_id='thread' AND run_attempt_id='b' AND node_id='root'",
                   (json.dumps(final),))
    collected = read_turn_usage(projection, "thread", ["first", "next"])
    assert collected["input_tokens"] == 120
    ssh = SimpleNamespace(run=AsyncMock(return_value=json.dumps(collected).encode()))
    telemetry = await read_hub_turn_usage(ssh, "thread", ["first", "next"])
    backend = backend_hub.HubBackend("hub-gpt-6.2-sol", ".")
    meta = backend._turn_end(True, "end_turn", "", telemetry).metadata
    assert meta["accuracy"] == "reported"
    if final_context["usedTokens"] is True:
        assert not meta["context_known"]
    else:
        assert meta["context_known"]
        assert (meta["context_tokens"], meta["max_tokens"]) == (370, 1024)
