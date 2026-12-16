import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, hub_usage
from app.events import AgentEvent
from app.models import PROVIDER_METADATA
from app.routes import sessions
from app.session import AgentSession
from app.session_turns import _unknown_quota_snapshot
from app.usage_contract import AggregateUsage, KnownContext, TurnUsage, UnknownContext


ANTIGRAVITY_MODEL = "antigravity/gemini-4-neon-medium"
HUB_MODEL = "hub-gemini-4-neon"


@pytest.fixture
def make_session(monkeypatch, tmp_path):
    db.init_db()
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    monkeypatch.setattr("app.session_turns._cached_quota_snapshot", lambda *_: _unknown_quota_snapshot())

    def make(model=ANTIGRAVITY_MODEL, **fields):
        session = AgentSession(
            id="usage-session", name="usage-session", scope="/example/project",
            cwd=str(tmp_path), model=model, backend_type="antigravity", **fields,
        )
        monkeypatch.setattr(session, "_spawn_bg", lambda coro: coro.close())
        monkeypatch.setattr(session._turns, "after_turn_idle_actions", lambda *args, **kwargs: None)
        return session

    return make


async def finish_turn(session, metadata, usage=None):
    db.save_session(session._to_db_dict())
    session._turns.handle_turn_end(AgentEvent("turn_end", metadata=metadata, usage=usage))
    await asyncio.gather(*session._log_futures)
    await session._drain_persist()
    with db._conn() as conn:
        row = conn.execute(
            """SELECT u.*, m.normalized_json
               FROM turn_usage u JOIN turn_usage_measurements m USING (event_id)
               WHERE u.event_id = ?""",
            (metadata["event_id"],),
        ).fetchone()
    return row


def assert_totals(session, row, cost):
    persisted = db.get_session(session.id)
    assert session.cost_usd == persisted["cost_usd"] == cost
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_create_tokens"):
        field = f"total_{key}"
        assert getattr(session, field) == persisted[field] == row[key]


@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown", [False, True])
async def test_estimated_turn_reaches_both_tables_and_preserves_current_context(make_session, cooldown):
    session = make_session(session_id="native-id")
    session._last_cost = 0.5
    typed = TurnUsage(AggregateUsage(0, 0, accuracy="unknown"), KnownContext(150, 1000, 15))
    row = await finish_turn(session, {
        **typed.metadata(),
        "event_id": "estimated-turn",
        "session_id": "native-id",
        "stop_reason": "antigravity_cooldown" if cooldown else "end_turn",
        "ok": not cooldown,
        "cost_usd": None,
        "cost_unaccounted": True,
        "estimated_usage": {
            "cost_usd": 0.25, "input_tokens": 120, "output_tokens": 25,
            "cache_read_tokens": 75, "cache_create_tokens": 5,
            "normalized": {"accuracy": "estimated", "warm_cache": True},
        },
    }, typed)

    assert session._last_context["total_tokens"] == 150
    assert session._last_context["max_tokens"] == 1000
    assert db.get_session(session.id)["provider_cost_baseline_usd"] == 0.5
    usage = json.loads(row["normalized_json"])
    if cooldown:
        assert_totals(session, row, 0.0)
        assert row["cost_usd"] is None and row["cost_unaccounted"] == 1
        assert row["input_tokens"] == row["output_tokens"] == 0
        assert usage["accuracy"] == "unknown"
        assert session._last_context["cache_hit"] is None
        assert session._last_context["cache_hit_accuracy"] == "unknown"
    else:
        assert_totals(session, row, 0.25)
        assert row["cost_usd"] == 0.25 and row["cost_unaccounted"] == 0
        assert (row["input_tokens"], row["output_tokens"]) == (120, 25)
        assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (75, 5)
        assert usage["accuracy"] == "estimated" and usage["warm_cache"] is True
        assert session._last_context["cache_hit"] == 37.5
        assert session._last_context["cache_hit_accuracy"] == "estimated"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["metadata", "normalized", "estimate", "estimated_cost"])
async def test_free_turn_keeps_api_equivalent_separate(make_session, source):
    session = make_session(model=HUB_MODEL)
    typed = TurnUsage(
        AggregateUsage(100, 25, cache_read_tokens=30, input_includes_cache=True),
        UnknownContext(0, "missing provider context"),
    )
    metadata = {
        **typed.metadata(),
        "event_id": "free-turn",
        "billing_mode": "free",
        "cost_usd": 0.5,
        "cost_usd_cached": 0.5,
    }
    if source == "metadata":
        metadata["api_equivalent_usd"] = 0.5
    elif source == "normalized":
        metadata["normalized_usage"]["api_equivalent_usd"] = 0.5
    else:
        metadata.update(cost_usd=None, cost_unaccounted=True, estimated_usage={
            "cost_usd": 0.5, "input_tokens": 90, "output_tokens": 30,
            "cache_read_tokens": 15, "cache_create_tokens": 0,
        })
        if source == "estimate":
            metadata["estimated_usage"].update(cost_usd=0.25, api_equivalent_usd=0.5)

    row = await finish_turn(session, metadata, typed)

    assert_totals(session, row, 0.0)
    assert session.cost_usd_cached == 0.0
    assert row["cost_usd"] == 0.0 and row["cost_unaccounted"] == 0
    assert row["billing_mode"] == "free"
    assert json.loads(row["normalized_json"])["api_equivalent_usd"] == 0.5
    spend = hub_usage._spend()
    assert spend["last_24h"] == spend["last_7d"] == {"turns": 1, "cost_usd": 0.0}
    assert spend["by_model_7d"] == [{"model": HUB_MODEL, "turns": 1, "cost_usd": 0.0}]
    assert spend["by_project_7d"] == [{"project": "project", "turns": 1, "cost_usd": 0.0}]


def test_hub_spend_counts_legacy_estimates_without_charging_them(make_session):
    session = make_session(model=HUB_MODEL)
    for mode, cost in (("free", 6.0), ("subscription", 5.0), ("api_credit", 2.0), ("openrouter_credit", 1.0)):
        db.turn_usage_add(
            event_id=mode, session_id=session.id, scope=session.scope,
            runtime="hub", model=session.model, billing_mode=mode, ok=True,
            stop_reason="end_turn", cost_usd=cost, input_tokens=0, output_tokens=0,
            cache_read_tokens=0, cache_create_tokens=0,
            normalized_usage={"api_equivalent_usd": 8.0},
        )

    spend = hub_usage._spend()
    assert spend["last_24h"] == spend["last_7d"] == {"turns": 4, "cost_usd": 3.0}
    assert spend["by_model_7d"] == [{"model": HUB_MODEL, "turns": 4, "cost_usd": 3.0}]
    assert spend["by_project_7d"] == [{"project": "project", "turns": 4, "cost_usd": 3.0}]


@pytest.mark.parametrize(("metadata", "hit", "accuracy"), [
    ({}, None, "unknown"),
    ({"cache_hit": None}, None, "unknown"),
    ({"cache_hit": float("inf")}, None, "unknown"),
    ({"cache_hit": True, "input_tokens": 100}, None, "unknown"),
    ({"cache_hit": 0, "input_tokens": 100}, 0, "reported"),
    ({"cache_hit": 20.25}, 20.25, "reported"),
    ({"cache_hit": None, "input_tokens": 40, "cache_read": 50, "cache_create": 10}, 50, "reported"),
    ({"input_tokens": 100, "cache_read": 0}, 0, "reported"),
    ({"input_tokens": 100, "cache_read": 0, "normalized_usage": {"accuracy": "unknown"}}, None, "unknown"),
])
def test_cache_hit_requires_a_measurement(make_session, metadata, hit, accuracy):
    session = make_session()
    session._cost.update_context_from_turn({"cache_hit": 90})
    session._cost.update_context_from_turn(metadata)
    assert session._last_context["cache_hit"] == hit
    assert session._last_context["cache_hit_accuracy"] == accuracy


def test_cache_hit_uses_typed_prompt_semantics(make_session):
    session = make_session()
    typed = TurnUsage(
        AggregateUsage(100, 25, cache_read_tokens=30, input_includes_cache=True),
        UnknownContext(0, "missing provider context"),
    )
    session._cost.update_context_from_turn({"cache_hit": None}, typed)
    assert session._last_context["cache_hit"] == 30
    assert session._last_context["cache_hit_accuracy"] == "reported"


def test_antigravity_cache_policy():
    policy = PROVIDER_METADATA["antigravity"]
    assert policy.cache_ttl_seconds == 3300
    assert policy.cache_ttl_approximate is True


@pytest.mark.parametrize(("model", "cached_max", "expected"), [
    (ANTIGRAVITY_MODEL, 0, 1_000_000),
    (ANTIGRAVITY_MODEL, 1_048_576, 1_048_576),
    (ANTIGRAVITY_MODEL, True, 1_000_000),
    ("claude-opus-4-6[1m]", 0, 1_000_000),
    ("retired-model", 0, 0),
])
def test_unloaded_context_uses_cached_limit_or_registry(make_session, monkeypatch, model, cached_max, expected):
    session = make_session(model=model, loaded=False)
    session._last_context = {
        "max_tokens": cached_max, "percentage": 10, "total_tokens": 100_000,
        "known": True, "cache_hit": None, "cache_hit_accuracy": "unknown",
    }
    monkeypatch.setattr(sessions.manager, "get_by_name", lambda *_: session)
    app = FastAPI()
    app.include_router(sessions.router)

    response = TestClient(app).get(f"/api/sessions/{session.name}/context", params={"scope": session.scope})

    assert response.status_code == 200
    assert response.json() == {**session._last_context, "max_tokens": expected}
