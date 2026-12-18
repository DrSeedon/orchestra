"""Synthetic ACP turns and the persisted events consumed by workflow agents."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import backend_antigravity, backend_hub, workflow_runner, workflow_sdk as sdk
from app.events import AgentEvent
from tests.test_antigravity_turn_health import ending, offline_acp, result, text_update, turn
from tests.test_workflow_sdk import api


NOT_FOUND = "\n⚠ NOT_FOUND (code 404): Requested entity was not found.\n"
EXHAUSTED = (
    "\n⚠ agent executor error: generating and executing: A response attempt was discarded "
    "due to an unspecified provider stop reason Output retries exhausted after 4 attempts\n"
)
SHORT_404 = "⚠ NOT_FOUND (code 404)"
UNAVAILABLE = (
    "⚠ agent executor error: generating and executing: backend unavailable: "
    "Output retries exhausted after 3 attempts"
)
VARIANTS = [
    SHORT_404,
    "⚠️ NOT_FOUND (code 404): Unknown resource.",
    UNAVAILABLE,
    "⚠ agent executor error: generating and executing: timeout. Output retries exhausted after 1 attempt.",
]
ANSWERS = [
    "Example:" + NOT_FOUND,
    EXHAUSTED + "The next attempt worked.",
    f"```text{NOT_FOUND}```",
    "> " + EXHAUSTED.strip(),
    "⚠ Verify the settings before continuing.",
    "⚠ agent executor error: transient, recovered",
    f'"{SHORT_404}"',
    SHORT_404 + " was the previous warning.",
    NOT_FOUND + "Recovered.",
    "⚠ NOT_FOUND (code 403): Other warning.",
    UNAVAILABLE + "\nThe next attempt worked.",
    UNAVAILABLE + " (recovered)",
    "⚠ agent executor error: generating and executing: recovered after 3 attempts",
    "⚠ Output retries exhausted after 3 attempts",
]


@pytest.fixture
def relay_backend(offline_acp, tmp_path, monkeypatch):
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", "0")
    return backend_antigravity.AntigravityBackend(SimpleNamespace(
        model="hub-gemini-4-neon", cwd=str(tmp_path), system_prompt="",
        mcp_servers={}, context_limit=1000000, resume_session_id=None,
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [NOT_FOUND, EXHAUSTED, *VARIANTS, *ANSWERS])
async def test_relay_split_reply_uses_complete_assistant_output(relay_backend, monkeypatch, reply):
    rows = [text_update(reply[:2]), text_update(reply[2:14]), text_update(reply[14:])]
    events, calls = await turn(relay_backend, monkeypatch, result(), rows=rows)
    meta = ending(events).metadata
    assert meta["billing_mode"] == "free"
    assert meta["assistant_text"] == reply
    assert "".join(event.content for event in events if event.type == "text") == reply
    assert [method for method, _ in calls].count("session/prompt") == 1
    assert meta["ok"] is (reply in ANSWERS)
    if reply in ANSWERS:
        assert meta["stop_reason"] == "end_turn"
    else:
        assert meta["stop_reason"] == meta["model_error"] == "provider_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    {"ok": False}, {"error": {"message": "failed"}}, {"isError": True},
    {"status": "failed"}, {"errorMessage": "failed"},
])
async def test_relay_explicit_failure_wins_over_end_turn(relay_backend, monkeypatch, failure):
    events, _ = await turn(relay_backend, monkeypatch, {**result(), **failure}, rows=[text_update("partial")])
    meta = ending(events).metadata
    assert not meta["ok"] and meta["stop_reason"] == "provider_error"
    assert meta["assistant_text"] == "partial"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [NOT_FOUND, EXHAUSTED, *VARIANTS, "Example:" + NOT_FOUND])
async def test_remote_hub_terminal_preserves_reply(tmp_path, reply):
    async def completed(message):
        yield AgentEvent("text", reply)

    backend = backend_hub.HubBackend("hub-gemini-4-neon", str(tmp_path))
    backend._ssh = object()
    backend._turn_active = True
    backend._pending = "check"
    backend._run_turn = completed
    text, terminal = [event async for event in backend.events()]
    assert text.content == reply
    assert terminal.metadata["ok"] is (reply in ANSWERS)
    assert terminal.metadata["stop_reason"] == ("end_turn" if reply in ANSWERS else "provider_error")


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", VARIANTS)
async def test_variant_banner_is_a_failed_workflow_turn(api, reply):
    api.answers = [reply]
    with pytest.raises(sdk.WorkflowError, match="provider_error") as raised:
        await sdk.agent("check", model="worker")
    assert not raised.value.result.ok and raised.value.result.text == reply
    assert len(api.delivery_ids) == 1


@pytest.mark.asyncio
async def test_parallel_replayed_banners_keep_raw_diagnostics_and_order(api):
    api.answers = [NOT_FOUND, *ANSWERS, EXHAUSTED]
    replies = api.answers.copy()
    results = await sdk.parallel(replies, lambda _: sdk.agent("check", model="worker"))
    assert [item.text for item in results] == replies
    assert [item.ok for item in results] == [False, *([True] * len(ANSWERS)), False]
    assert all(item.error and "provider_error" in item.error for item in (results[0], results[-1]))
    assert all(item.error is None for item in results[1:-1])
    workflow_runner.persist(api.workflow, None, 1)
    saved = json.loads(Path(sdk.RESULTS_PATH).read_text())
    assert saved["results"][0]["text"] == NOT_FOUND
    assert saved["workers"][-1]["error"] == results[-1].error


@pytest.mark.asyncio
async def test_banner_fail_fast_cancels_sibling(api):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    api.answers = [EXHAUSTED]

    async def work(item):
        if item:
            await started.wait()
            return await sdk.agent("check", model="worker")
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(sdk.WorkflowError, match="provider_error") as raised:
        await asyncio.wait_for(sdk.parallel([0, 1], work, fail_fast=True), timeout=3)
    assert cancelled.is_set()
    assert raised.value.result.text == EXHAUSTED
    assert not raised.value.result.ok


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["end_turn", "provider_error"])
async def test_failed_second_turn_keeps_text_without_schema_retry(api, reason):
    worker = sdk.agent(model="worker")
    first = await worker("first")
    api.streams = [[dict(id=3, type="text", content=NOT_FOUND),
                    dict(id=4, type="status", content=f"turn ended ({reason}, 1 turns)")]]
    with pytest.raises(sdk.WorkflowError, match="provider_error") as raised:
        await worker("second", schema={"type": "object"})
    assert worker.closed and worker.turns == [first, raised.value.result]
    assert first.ok and first.text == "hello" and not first.error
    assert not worker.turns[1].ok and worker.turns[1].text == NOT_FOUND
    assert api.calls.count(("POST", "send")) == 1


@pytest.mark.asyncio
async def test_banner_in_schema_repair_is_provider_failure(api):
    api.answers = ["invalid", EXHAUSTED]
    with pytest.raises(sdk.WorkflowError, match="provider_error") as raised:
        await sdk.agent("check", model="worker", schema={"type": "object"})
    assert raised.value.result.text == EXHAUSTED
    assert api.calls.count(("POST", "send")) == 1


@pytest.mark.asyncio
async def test_late_receipt_and_failed_terminal_keep_current_diagnostic(api):
    api.states = ["QUEUED", "SUBMITTED"]
    api.streams = [[
        dict(id=1, type="text", content="previous"),
        dict(id=3, type="text", content=NOT_FOUND),
        dict(type="__delivery", delivery_state="SUBMITTED", user_log_id=2),
        dict(id=4, type="status", content="turn ended (end_turn)", ok=False, error="provider_error"),
    ]]
    with pytest.raises(sdk.WorkflowError, match="provider_error") as raised:
        await sdk.agent("check", model="worker")
    assert raised.value.result.text == NOT_FOUND


@pytest.mark.asyncio
async def test_restart_discards_error_from_previous_window(api):
    api.streams = [[
        dict(id=1, type="text", content=NOT_FOUND),
        dict(id=2, type="user_message", origin_detail={"subtype": "restart"}),
        dict(id=3, type="text", content="finished"),
        dict(id=4, type="status", content="turn ended (end_turn)"),
    ]]
    reply = await sdk.agent("check", model="worker")
    assert reply.ok and reply.text == "finished"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["ok", "provider_error"])
async def test_log_fallback_matches_current_terminal_only(api, monkeypatch, reason):
    api.streams = [[dict(id=4, type="status", content=f"turn ended ({reason})")]]
    request = sdk._api

    async def logs(method, path, **kwargs):
        if path.endswith("/logs"):
            return [dict(id=3, type="text", content=EXHAUSTED),
                    dict(id=5, type="text", content="unrelated next turn")]
        return await request(method, path, **kwargs)

    monkeypatch.setattr(sdk, "_api", logs)
    with pytest.raises(sdk.WorkflowError, match="provider_error") as raised:
        await sdk.agent("check", model="worker")
    assert raised.value.result.text == EXHAUSTED
