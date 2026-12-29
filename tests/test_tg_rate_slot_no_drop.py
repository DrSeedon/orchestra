"""Offline regression tests for shared Telegram group pacing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import tg_bridge as tg
from tests.test_tg_outgoing_calls import MIRROR, PRIMARY, row, stream_world  # noqa: F401


CHAT = -901
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def group(monkeypatch):
    calls = []

    async def send(chat_id, text, *, message_thread_id, **kwargs):
        calls.append((message_thread_id, text))
        return SimpleNamespace(message_id=len(calls))

    async def edit(text, *, chat_id, message_id, **kwargs):
        calls.append((message_id, text))
        return True

    monkeypatch.setattr(tg, "bot", SimpleNamespace(send_message=send, edit_message_text=edit))
    state = await tg._tg_delivery_state_for(CHAT)
    try:
        yield state, calls
    finally:
        await tg._clear_tg_chat(CHAT)
        await asyncio.gather(*tg._tg_result_tasks, return_exceptions=True)


async def test_group_burst_keeps_progress_and_coalesces_waiting_edits(group, caplog):
    state, calls = group
    await tg._tg_send_safe(CHAT, "reply", 11, important=True)
    await asyncio.sleep(0.05)
    bubble = await tg._tg_send_safe(CHAT, "progress", 22, telemetry_key=("progress", 22))
    edit = await tg._tg_edit_message_safe(CHAT, 33, "old", telemetry_key=("edit", 33))
    await asyncio.sleep(0)
    latest = await tg._tg_edit_message_safe(CHAT, 33, "latest", telemetry_key=("edit", 33))

    results = await asyncio.wait_for(asyncio.gather(bubble, edit, latest), timeout=5)

    assert calls == [(11, "reply"), (22, "progress"), (33, "latest")]
    assert all(results)
    assert state.telemetry_coalesced == 1
    assert state.telemetry_dropped == 0
    assert "rate slot unavailable" not in caplog.text
    times = list(state.rate_history)
    assert len(times) == 3
    assert all(b - a >= tg._TG_GROUP_INTERVAL - 1e-8 for a, b in zip(times, times[1:]))


async def test_reliable_wakes_dispatcher_and_takes_next_slot(group, monkeypatch):
    state, calls = group
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 5)
    await tg._tg_send_safe(CHAT, "first", 11, important=True)
    pending = await tg._tg_send_safe(CHAT, "progress", 22)
    await asyncio.sleep(0)
    assert state.in_flight is None
    assert not state.telemetry[("send_message", 22)].in_flight

    # Release the rate limit without waking the dispatcher. Only admission of
    # the reply can interrupt the original five-second wait.
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 0)
    reply = tg._tg_send_safe(CHAT, "urgent", 33, important=True)
    await asyncio.wait_for(asyncio.gather(reply, pending), timeout=1)
    assert calls == [(11, "first"), (33, "urgent"), (22, "progress")]
    assert state.telemetry_dropped == 0


async def test_topic_status_waking_for_same_slot_does_not_discard_progress(group, monkeypatch):
    state, calls = group
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 0.05)
    await tg._tg_send_safe(CHAT, "reply", 11, important=True)
    sleeping, resume = asyncio.Event(), asyncio.Event()
    real_sleep = asyncio.sleep

    async def hold_status(delay):
        # The interval has elapsed but the status task has not resumed yet.
        tg._tg_last_send[CHAT] -= delay
        sleeping.set()
        await resume.wait()

    with monkeypatch.context() as patch:
        patch.setattr(tg.asyncio, "sleep", hold_status)
        status = asyncio.create_task(tg._tg_reserve_rate_slot(CHAT, state))
        try:
            await asyncio.wait_for(sleeping.wait(), timeout=1)
            progress = await tg._tg_send_safe(CHAT, "progress", 22)
            await real_sleep(0)
            assert state.in_flight is None
        finally:
            resume.set()
            await status

    assert await asyncio.wait_for(progress, timeout=1)
    assert calls == [(11, "reply"), (22, "progress")]
    assert state.telemetry_dropped == 0


async def test_short_group_window_preserves_ordered_barrier(group, monkeypatch):
    state, calls = group
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 0)
    monkeypatch.setattr(tg, "_TG_GROUP_WINDOW_SECONDS", 0.05)
    state.rate_history.extend([state.loop.time()] * tg._TG_GROUP_WINDOW_MAX)

    async def marker():
        calls.append((11, "marker"))
        return True

    before = await tg._tg_send_safe(CHAT, "before", 11)
    ordered = await tg._tg_call_safe(CHAT, marker, important=True, ordered=True, wait_result=False)
    after = await tg._tg_send_safe(CHAT, "after", 11)
    await asyncio.wait_for(asyncio.gather(before, ordered, after), timeout=2)

    assert calls == [(11, "before"), (11, "marker"), (11, "after")]
    assert state.telemetry_dropped == 0


@pytest.mark.parametrize("reason", ["flood", "window", "expired"])
async def test_unreachable_slot_settles_and_releases_telemetry(group, reason):
    state, calls = group
    now = state.loop.time()
    if reason == "flood":
        tg._tg_flood_until[CHAT] = now + tg._TG_TELEMETRY_MAX_AGE + 1
    elif reason == "window":
        state.rate_history.extend([now] * tg._TG_GROUP_WINDOW_MAX)
    first = await tg._tg_send_safe(CHAT, "old", 11)
    second = await tg._tg_send_safe(CHAT, "new", 11)
    if reason == "expired":
        state.telemetry[("send_message", 11)].enqueued_at -= tg._TG_TELEMETRY_MAX_AGE

    assert await asyncio.wait_for(asyncio.gather(first, second), timeout=1) == [None, None]
    assert state.telemetry_dropped == 2
    assert not state.telemetry and state.in_flight is None
    assert not calls
    tg._tg_flood_until.pop(CHAT, None)
    state.rate_history.clear()
    await asyncio.wait_for(tg._tg_send_safe(CHAT, "reply", 22, important=True), timeout=1)
    assert calls == [(22, "reply")]


async def test_stream_reliable_status_and_subagent_completion_survive_pacing(stream_world, monkeypatch):
    bot, run = stream_world
    monkeypatch.setattr(tg, "_STATUS_RELIABLE", frozenset({"ready"}))
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 0.05)
    send = AsyncMock(wraps=tg._tg_send_safe)
    monkeypatch.setattr(tg, "_tg_send_safe", send)
    await run(
        row("status", "ready"),
        row("subagent_end", "shell | type=local_bash | status=ok"),
        row("subagent_end", "review | type=local_agent | status=ok"),
    )

    for destination in (PRIMARY, MIRROR):
        assert [item.text for item in bot.sent if item.destination == destination] == [
            "⚡ ready", "✅ Sub-agent done: review",
        ]
        assert tg._tg_delivery_states[destination[0]].telemetry_dropped == 0
    assert len(send.await_args_list) == 4
    assert all(call.kwargs["important"] for call in send.await_args_list)
