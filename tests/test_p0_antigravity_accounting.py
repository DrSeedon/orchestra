"""Offline turn accounting and manual compact contracts."""

import asyncio
import json
import time
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import acp_mux, antigravity_acp, backend_antigravity as agy, db
from app.events import MessageProvenance
from app.routes import system
from app.usage_contract import KnownContext
from tests.test_acp_mux_v2_daemon_v1349 import MODEL, connect, listener, short_path, vendor
from tests.test_antigravity_acp import stand
from tests.test_antigravity_acp_r2 import real_session, send_and_finish


@asynccontextmanager
async def compact_listener(stand, monkeypatch):
    stand.home.chmod(0o700)
    # Keep the profile itself a directory for lstat and shorten both socket endpoints.
    with short_path(stand.home.parent) as parent:
        home = parent / stand.home.name
        monkeypatch.setattr("app.acp_mux_policy.mux_home_for_session", lambda _: home)
        async with listener(home, "orchestra"):
            yield


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["direct", "mux", "mux_error"])
async def test_compact_post_ack_persists_summary(stand, real_session, monkeypatch, transport):
    session = real_session
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0")
    external = transport != "direct"
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", str(int(external)))
    monkeypatch.setattr(acp_mux, "_egress", AsyncMock())
    monkeypatch.setattr(acp_mux, "_native_boundary", lambda: None)
    async with compact_listener(stand, monkeypatch) if external else nullcontext():
        await send_and_finish(session, "INITIAL_CONTEXT")
        old_id = session.session_id
        owner = antigravity_acp.get_profile(stand.home)
        assert old_id in owner.sessions
        if external:
            assert session._backend._mux is not None and session._backend._owner is None
        if transport == "mux_error":
            close = AsyncMock(side_effect=ConnectionResetError())
            monkeypatch.setattr(agy.AcpMuxClient, "close_session", close)
        result = await session.compact(provenance=MessageProvenance("user", ("owner",), "manual_compact"))
        assert result["ok"], result
        await session._drain_persist()
        assert session.session_id != old_id
        assert session.last_summary == result["summary"] == db.get_session(session.id)["last_summary"]
        assert session.last_summary
        assert session.session_id_history[-1]["session_id"] == old_id
        if session._acp_log_tail:
            await session._acp_log_tail
        assert any(row["type"] == "compact_event" and json.loads(row["content"]).get("status") == "complete"
                   for row in db.get_logs(session.id))
        if transport == "mux_error":
            close.assert_awaited_once_with(old_id)
        else:
            assert old_id not in owner.sessions
            await send_and_finish(session, "after compact")
            assert session._last_turn_ok


@pytest.mark.asyncio
async def test_accounting_wire_parity_and_client_fallback(vendor, monkeypatch):
    import tests.test_acp_mux_v2_daemon_v1349 as fixtures

    fake, home = vendor
    now = 20_000.0
    monkeypatch.setattr(acp_mux, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    monkeypatch.setattr(fixtures, "UPDATES", [
        {"sessionUpdate": "usage_update", "used": used, "size": 200_000}
        for used in (150_000, 150_000, 75_000)
    ])
    results = []
    async with listener(home, "orchestra") as mux:
        for version in (2, 1):
            if version == 1:
                # The default offline v1 peer check needs the actual temp directory.
                mux.peer_auth = lambda writer, path: acp_mux._trusted_peer(writer, path.resolve())
            async with connect(mux) as client:
                last = now - 50 * 60
                if version == 2:
                    await client.hello()
                    sid = (await client.prepare(home))["sessionId"]
                    await client.prompt(sid, lastTurnAt=last)
                else:
                    await client.call("session/open", token="a" * 64, origin="telegram", cwd=str(home))
                    await client.send("session/prompt", sessionId=None, origin="telegram", model=MODEL,
                                      turnId="a" * 32, lastTurnAt=last, blocks=[{"type": "text", "text": "test"}])
                    sid = (await client.read())["params"]["sessionId"]
                assert (await client.read())["method"] == "session/submitted"
                for _ in fixtures.UPDATES:
                    assert (await client.read())["method"] == "session/update"
                now += 7 * 60
                fake.pending[sid].set_result({"stopReason": "end_turn"})
                result = (await client.read())["result"]["accounting"]
                assert result["warm_cache"] and result["accuracy"] == "estimated"
                assert result["usage_steps"] == [150_000, 75_000]
                assert result["api_calls"] == 2 and result["cache_read_tokens"] == 225_000
                assert result["context_reset"].pop("session_id") == sid
                assert result["context_reset"]["new_pct"] == 37.5
                assert result["reported"] == {}
                assert result["quota_delta_pct"] is result["quota_delta_5h_pct"] is result["quota_delta_shared"] is None
                results.append({k: v for k, v in result.items()
                                if k not in ("turn_duration_ms", "duration_basis", "baselineKnown")})
    assert results[0] == results[1]


def backend(tmp_path, model="antigravity/" + MODEL):
    return agy.AntigravityBackend(SimpleNamespace(
        model=model, cwd=tmp_path, system_prompt="", mcp_servers={}, context_limit=200_000,
        resume_session_id="native", profile="",
    ))


@pytest.mark.parametrize("reported", [True, False])
def test_free_relay_distinguishes_api_equivalent(tmp_path, monkeypatch, reported):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    b = backend(tmp_path, "hub-gemini-4-neon")
    assert b._relay_spec is not None
    usage = {"input_tokens": 10_000, "output_tokens": 500} if reported else None
    meta = b._end(ok=True, usage=usage, terminal={}, context=KnownContext(10_000, 200_000, 5)).metadata
    assert meta["billing_mode"] == "free"
    assert meta["cost_usd"] == meta["cost_usd_cached"] == 0
    assert meta["normalized_usage"]["accuracy"] == ("reported" if reported else "estimated")
    assert meta["normalized_usage"]["api_equivalent_usd"] == meta["api_equivalent_usd"] > 0
    if not reported:
        assert meta["estimated_usage"]["cost_usd"] == 0
        assert meta["estimated_usage"]["api_equivalent_usd"] == meta["api_equivalent_usd"]


def test_mux_accounting_is_authoritative_across_steers(tmp_path, monkeypatch):
    b = backend(tmp_path)
    b._mux = object()
    monkeypatch.setattr(agy, "estimate_antigravity_turn_usage", Mock(side_effect=AssertionError))
    for used in (110_000, 115_000):
        b._mux_reported({"accounting": {
            "accuracy": "estimated", "warm_cache": True, "input_tokens": 0, "cache_read_tokens": used,
            "output_tokens": 100, "reasoning_tokens": 7, "cost_usd": 0.53, "api_calls": 1,
            "context_tokens": used, "quota_delta_pct": 0.25, "quota_delta_5h_pct": 1.0,
            "quota_delta_shared": False, "usage_steps": [used],
        }})
    meta = b._end(ok=True, terminal=None).metadata
    assert meta["normalized_usage"]["accuracy"] == "estimated"
    assert meta["normalized_usage"]["cache_read"] == 225_000
    assert meta["estimated_usage"]["cost_usd"] == 1.06
    assert meta["warm_cache"] is True and meta["api_calls"] == 2
    assert meta["quota_delta_pct"] == 0.5 and meta["quota_delta_5h_pct"] == 2.0
    assert meta["reasoning_tokens"] == 14


def quota_cache(pool="gemini"):
    return {
        "ts": 1.0,
        "data": {pool + "-weekly": {"remaining_fraction": 0.76, "reset_time": "week"}},
        "five_hour": {pool + "-5h": {"remaining_fraction": 0.9, "reset_time": "short"}},
    }


@pytest.mark.parametrize("model,pool", [
    (MODEL, "gemini"), ("gemini-4-argon-high", "gemini-argon-wtu"), ("claude-sonnet-5-5-high", "3p"),
])
def test_quota_observations_and_resets(model, pool, monkeypatch):
    cache = quota_cache(pool)
    monkeypatch.setattr(system, "_antigravity_usage_cache", cache)
    assert agy._current_seven_day_utilization(model) == 24
    observation = agy._QuotaTurn(model)
    try:
        assert set(observation.deltas().values()) == {None}
        cache["ts"] = 2.0
        assert observation.deltas() == {"quota_delta_pct": 0, "quota_delta_5h_pct": 0, "quota_delta_shared": False}
        weekly = cache["data"][pool + "-weekly"]
        short = cache["five_hour"][pool + "-5h"]
        weekly["remaining_fraction"] = 0.723456
        short["remaining_fraction"] = 0.88
        assert observation.deltas() == {
            "quota_delta_pct": 3.6544, "quota_delta_5h_pct": 2, "quota_delta_shared": False,
        }
        weekly["reset_time"] = "next"
        short["remaining_fraction"] = 0.95
        assert set(observation.deltas().values()) == {None}
        cache["data"][pool + "-weekly"] = {"utilization": 36.0, "reset_time": "week"}
        cache["five_hour"] = {}
        assert observation.deltas() == {"quota_delta_pct": 12, "quota_delta_5h_pct": None, "quota_delta_shared": False}
    finally:
        observation.close()


@pytest.mark.asyncio
async def test_overlapping_turns_mark_both_deltas_shared(tmp_path, monkeypatch):
    cache = quota_cache()
    monkeypatch.setattr(system, "_antigravity_usage_cache", cache)
    started, finish = asyncio.Event(), asyncio.Event()

    async def run(index):
        b = backend(tmp_path)
        b._owner = SimpleNamespace(epoch="epoch")
        b._submission = None

        async def attempt(*args, **kwargs):
            if index == 0:
                started.set()
                await finish.wait()
            else:
                cache["ts"] = 2
                cache["data"]["gemini-weekly"]["remaining_fraction"] = 0.72
                cache["five_hour"]["gemini-5h"]["remaining_fraction"] = 0.85
            b._update({"sessionUpdate": "usage_update", "used": 35_000, "size": 200_000})
            b._queue.put_nowait(b._end(ok=True, context=b._context))

        b._run_attempt = attempt
        await b._run("test")
        return (await b._queue.get()).metadata

    first = asyncio.create_task(run(0))
    await started.wait()
    second = await run(1)
    finish.set()
    for meta in (await first, second):
        for source in (meta, meta["normalized_usage"], meta["estimated_usage"]):
            assert source["quota_delta_pct"] == 4 and source["quota_delta_5h_pct"] == 5
            assert source["quota_delta_shared"] is True
    assert not any(agy._QuotaTurn._active.values())


def test_standalone_mux_uses_its_own_quota_cache(tmp_path, monkeypatch):
    cache = quota_cache()
    monkeypatch.setattr(agy, "standalone_quota_cache", cache)
    conn = acp_mux.Connection(tmp_path, None)
    conn.owner = SimpleNamespace(usage_totals={}, cost_totals={})
    conn.session_id, conn.turn_model, conn.standalone = "sid", MODEL, True
    acp_mux._begin_accounting(conn, {})
    try:
        cache["ts"] = 2
        cache["data"]["gemini-weekly"]["remaining_fraction"] = 0.745
        cache["five_hour"]["gemini-5h"]["remaining_fraction"] = 0.83
        accounting = conn.account({})
    finally:
        conn.quota_turn.close()
    assert accounting["quota_delta_pct"] == 1.5
    assert accounting["quota_delta_5h_pct"] == 7
    assert accounting["quota_delta_shared"] is False


@pytest.mark.parametrize("before,after,new_sid,detect", [
    (120_000, 70_000, False, True), (200_000, 130_000, False, True),
    (119_999, 30_000, False, False), (200_000, 130_001, False, False),
    (120_000, 71_000, False, False), (170_000, 0, False, False), (170_000, 70_000, True, False),
])
def test_hidden_compact_inter_turn_thresholds(tmp_path, before, after, new_sid, detect):
    b = backend(tmp_path)
    b._end(ok=True, context=KnownContext(before, 200_000, 90))
    if new_sid:
        b.session_id = "fresh"
    result = b._end(ok=True, context=KnownContext(after, 200_000, 30)).metadata
    assert bool(result["context_reset"]) is detect
    if detect:
        assert result["context_reset"]["session_id"] == "native"
        assert result["context_reset"]["prev_tokens"] == before
    if new_sid:
        assert not result["estimated_usage"]["warm"]


@pytest.mark.asyncio
async def test_observed_steps_and_structured_session_event(tmp_path, real_session, monkeypatch):
    b = backend(tmp_path)
    for used in (170_000, 180_000, 180_000, 65_000):
        b._update({"sessionUpdate": "usage_update", "used": used, "size": 200_000})
    event = b._end(ok=True, context=b._context)
    meta = event.metadata
    assert meta["usage_steps"] == [170_000, 180_000, 65_000]
    assert meta["estimated_usage"]["input_tokens"] == 170_000
    assert meta["estimated_usage"]["cache_read_tokens"] == 245_000
    reset = meta["context_reset"]
    assert reset["prev_pct"] == 90 and reset["new_pct"] == 32.5
    log = Mock()
    monkeypatch.setattr(real_session, "_log", log)
    monkeypatch.setattr(real_session._turns, "handle_turn_end", Mock())
    real_session._handle_event(event)
    assert log.call_count == 1
    assert log.call_args.args[0] == "status"
    provenance = log.call_args.kwargs["provenance"]
    assert provenance.subtype == "hidden_autocompact" and json.loads(provenance.ref) == reset
    real_session._compacting = True
    real_session._handle_event(event)
    assert log.call_count == 1
