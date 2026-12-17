import asyncio
import json

import pytest

from app import db, hub_usage
from app.events import AgentEvent
from app.session import AgentSession
from app.session_turns import PRICE_MAY_BE_UNDERSTATED_MARKER, _unknown_quota_snapshot
from app.tg_bridge import _turn_anchor
from app.usage_analytics import build_usage_analytics
from app.usage_contract import AggregateUsage, KnownContext, TurnUsage


@pytest.fixture
def session(tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    monkeypatch.setattr("app.session_turns._cached_quota_snapshot", lambda *_: _unknown_quota_snapshot())
    session = AgentSession(
        id="test-turn", name="test-turn", scope="/example/project", cwd=str(tmp_path),
        model="hub-gemini-4-neon", backend_type="hub",
    )
    monkeypatch.setattr(session, "_spawn_bg", lambda coro: coro.close())
    monkeypatch.setattr(session._turns, "after_turn_idle_actions", lambda *args, **kwargs: None)
    db.save_session(session._to_db_dict())
    return session


async def finish_turn(session, **fields):
    usage = TurnUsage(AggregateUsage(100, 25), KnownContext(250, 1000, 25))
    session._turns.handle_turn_end(AgentEvent("turn_end", usage=usage, metadata={
        **usage.metadata(), "stop_reason": "end_turn", "num_turns": 2,
        "cost_usd": 0.0, "turn_duration_ms": 73000, **fields,
    }))
    await asyncio.gather(*session._log_futures)
    await session._drain_persist()
    with db._conn() as conn:
        return conn.execute(
            "SELECT content, event_id FROM logs "
            "WHERE session_id = ? AND type = 'status' AND content LIKE 'turn ended (%' "
            "ORDER BY id DESC LIMIT 1",
            (session.id,),
        ).fetchone()


def assert_anchor(status, cost):
    anchor = _turn_anchor(["🖥 first", "🖥 second"], 73.0, status)
    assert anchor.endswith(f"ход окончен · 1 мин · 2 действия · 🖥×2 · {cost}")


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"api_equivalent_usd": 0.3549, "normalized_usage": {"api_equivalent_usd": 0.9}},
    {"normalized_usage": {"api_equivalent_usd": 0.3549}},
    {"cost_usd": None, "estimated_usage": {"normalized": {"api_equivalent_usd": 0.3549}, "cost_usd": 0.9}},
    {"cost_usd": None, "estimated_usage": {"api_equivalent_usd": 0.3549, "cost_usd": 0.9}},
    {"cost_usd": None, "estimated_usage": {"cost_usd": 0.3549}},
], ids=["top-level", "reported", "estimated-normalized", "estimated-equivalent", "estimated-cost"])
async def test_free_turn_displays_resolved_equivalent_without_accruing_cost(session, fields):
    status = (await finish_turn(
        session, billing_mode="free", event_id="free-turn", price_may_be_understated=True, **fields,
    ))["content"]
    assert status.startswith("turn ended (end_turn, 2 turns, free · ~$0.35 API eq ")
    assert "$0.00" not in status and "$0.35 turn" not in status
    assert PRICE_MAY_BE_UNDERSTATED_MARKER in status
    assert "ctx:25%)" in status and "duration_ms=73000" in status
    assert_anchor(status, "~$0.35")

    with db._conn() as conn:
        row = conn.execute(
            "SELECT cost_usd, cost_unaccounted, normalized_json FROM turn_usage "
            "JOIN turn_usage_measurements USING (event_id) WHERE event_id = 'free-turn'"
        ).fetchone()
    assert db.get_session(session.id)["cost_usd"] == row["cost_usd"] == 0.0
    assert row["cost_unaccounted"] == 0
    assert json.loads(row["normalized_json"])["api_equivalent_usd"] == 0.3549
    spend = hub_usage._spend()
    assert spend["last_24h"] == spend["last_7d"] == {"turns": 1, "cost_usd": 0.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(("fields", "price"), [
    ({"api_equivalent_usd": 0.00003549}, "~$3.549e-05"),
    ({"api_equivalent_usd": 5e-324}, "~$4.941e-324"),
    ({"api_equivalent_usd": 1}, "~$1.00"),
    ({}, "free"),
    ({"api_equivalent_usd": 0}, "free"),
    ({"api_equivalent_usd": -0.35}, "free"),
    ({"api_equivalent_usd": True}, "free"),
    ({"api_equivalent_usd": "0.35"}, "free"),
    ({"api_equivalent_usd": float("nan")}, "free"),
    ({"api_equivalent_usd": float("inf")}, "free"),
    ({"api_equivalent_usd": 10**400}, "free"),
], ids=["tiny", "subnormal", "integer", "missing", "zero", "negative", "bool", "string", "nan", "inf", "oversized"])
async def test_free_turn_cost_display_handles_tiny_or_unusable_equivalents(session, fields, price):
    status = (await finish_turn(session, billing_mode="free", **fields))["content"]
    summary = "free" if price == "free" else f"free · {price} API eq"
    assert status.startswith(f"turn ended (end_turn, 2 turns, {summary} ctx:25%)")
    assert_anchor(status, price)


@pytest.mark.asyncio
async def test_status_only_analytics_preserves_free_paid_and_unknown_costs(session):
    estimated = await finish_turn(session, billing_mode="free", api_equivalent_usd=0.35, codex_speed="fast")
    unpriced = await finish_turn(session, billing_mode="free")
    assert estimated["event_id"] == unpriced["event_id"] == ""
    assert "Codex Fast · free · ~$0.35 API eq (API estimate)" in estimated["content"]
    assert_anchor(estimated["content"], "~$0.35")
    summary = build_usage_analytics(days=2)["summary"]
    assert summary["agent_turns"] == summary["priced_turns"] == 2
    assert summary["observed_cost_usd"] == 0.0

    paid = await finish_turn(session, billing_mode="api_credit", cost_usd=1.6, api_equivalent_usd=0.35)
    unknown = await finish_turn(session, billing_mode="subscription", cost_usd=None, api_equivalent_usd=0.35)
    assert paid["event_id"] == unknown["event_id"] == ""
    assert "$1.60 turn, $1.60 ctx, $1.60 session, $1.60 total ctx:25%" in paid["content"]
    assert_anchor(paid["content"], "$1.60")
    assert_anchor("turn ended ($1.60 turn)", "$1.60")
    assert "cost unaccounted" in unknown["content"] and "$" not in unknown["content"]
    assert "$" not in _turn_anchor(["🖥 first"], 73.0, unknown["content"])
    summary = build_usage_analytics(days=2)["summary"]
    assert summary["agent_turns"] == 4
    assert summary["priced_turns"] == 3
    assert summary["unaccounted_turns"] == 1
    assert summary["observed_cost_usd"] == 1.6
