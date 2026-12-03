"""V-1334 continuation recovery over the offline ACP stdio transport."""

import asyncio

import pytest

from app.native_voice import format_native_voice_tag
from tests.test_antigravity_acp import end, owner_message, stand, turn, wait_prompt  # noqa: F401


@pytest.mark.asyncio
async def test_two_steers_then_silent_prompt_releases_turn_without_stop(stand, tmp_path):
    backend = stand.backend()
    await backend.connect()
    owner = backend._owner
    owner.prompt_idle_timeout = 4
    owner.steer_first_response_timeout = .3
    owner.prompt_cancel_timeout = .06
    messages = [
        format_native_voice_tag(tmp_path / "initial.ogg", 12) + "\nSTEER_VOICE_BLOCK",
        format_native_voice_tag(tmp_path / "followup.ogg", 3) + "\nSTEER_VOICE_BLOCK",
        "STEER_SILENT",
    ]

    async with asyncio.timeout(2):
        for i, message in enumerate(messages, 1):
            await backend.send(owner_message(message))
            await backend.wait_for_submission()
            await wait_prompt(stand, i)
        events = [event async for event in backend.events()]
        await backend._task

    sid = backend.session_id
    assert not end(events).metadata["ok"]
    assert sum(event.type == "turn_end" for event in events) == 1
    assert any("steered prompt timed out waiting for provider activity; cancellation unconfirmed"
               in event.content for event in events if event.type == "error")
    assert sid in owner.uncertain_sessions
    wire = [row for row in stand.trace() if row["method"] in {
        "prompt_start", "prompt_end", "session/cancel",
    }]
    assert [row["method"] for row in wire] == [
        "prompt_start", "session/cancel", "prompt_end",
        "prompt_start", "session/cancel", "prompt_end",
        "prompt_start", "session/cancel",
    ]
    assert [row["text"] for row in wire if row["method"] == "prompt_start"] == messages
    assert all(row.get("session", row.get("params", {}).get("sessionId")) == sid for row in wire)

    async with asyncio.timeout(2):
        assert end(await turn(backend, "a new explicit input")).metadata["ok"]
    assert backend.session_id != sid or sid not in owner.uncertain_sessions
    assert [row["text"] for row in stand.trace() if row["method"] == "prompt_start"] == [
        *messages, "a new explicit input",
    ]


@pytest.mark.asyncio
async def test_steer_with_provider_activity_uses_normal_idle_watchdog(stand):
    backend = stand.backend()
    await backend.connect()
    owner = backend._owner
    owner.steer_first_response_timeout = .18
    owner.prompt_idle_timeout = .8
    async with asyncio.timeout(2):
        await backend.send(owner_message("BLOCK"))
        await wait_prompt(stand)
        await backend.send(owner_message("STEER_ACTIVITY_PAUSE"))
        await backend.wait_for_submission()
        events = [event async for event in backend.events()]
    # One thought update allows the rest of the prompt to exceed the first-response limit.
    assert end(events).metadata["ok"]
    assert sum(row["method"] == "session/cancel" for row in stand.trace()) == 1


@pytest.mark.asyncio
async def test_unconfirmed_steer_cancel_settles_both_queued_submissions(stand, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", ".25")
    backend = stand.backend()
    await backend.connect()
    backend._owner.prompt_idle_timeout = 4
    async with asyncio.timeout(2):
        await backend.send(owner_message("IGNORE_CANCEL"))
        await wait_prompt(stand)
        await backend.send(owner_message("queued voice"))
        first = backend._submission
        while not any(row["method"] == "session/cancel" for row in stand.trace()):
            await asyncio.sleep(.01)
        await backend.send(owner_message("queued followup"))
        second = backend._submission
        events = [event async for event in backend.events()]
        results = await asyncio.gather(first, second, return_exceptions=True)

    assert not end(events).metadata["ok"]
    assert [str(error) for error in results] == ["ACP steer cancellation unconfirmed"] * 2
    assert backend.session_id in backend._owner.uncertain_sessions
    assert [row["text"] for row in stand.trace() if row["method"] == "prompt_start"] == ["IGNORE_CANCEL"]
