"""Synthetic terminal failures across ACP, Hub and workflow replay."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import antigravity_acp as acp, backend_hub as hub, workflow_sdk as sdk
from app.acp_mux_client import MuxTurnEnd
from app.events import AgentEvent
from tests.test_antigravity_turn_health import (
    backend_factory, ending, offline_acp, result, text_update, turn,
)
from tests.test_workflow_provider_errors import relay_backend
from tests.test_workflow_sdk import api


BANNER = "\n⚠ request failed (code 413): Maximum request body size 201326592 exceeded.\n"
SIZE_LIMIT = "Maximum request body size 201326592 exceeded."
REASON = "request_too_large"
BODY = "synthetic-body-marker"
TOOL = dict(sessionUpdate="tool_call", toolCallId="read", name="read_file",
            status="completed", rawOutput=BANNER)


def assert_rejected(events):
    meta = ending(events).metadata
    assert meta["ok"] is False
    assert meta["stop_reason"] == REASON, [event.content for event in events]
    assert BODY not in repr(events)
    assert not any(event.type == "error" for event in events)
    assert not any((event.metadata or {}).get("antigravity_quota_cooldown") for event in events)
    return meta


@pytest.mark.asyncio
@pytest.mark.parametrize("banner", [BANNER, BANNER.strip().rstrip("."), BANNER.replace("⚠", "⚠️")])
async def test_two_terminal_banners_after_tools_and_prose(relay_backend, monkeypatch, banner):
    for count in (1, 2):
        rows = [text_update("Checking files."), *[dict(TOOL, toolCallId=str(i)) for i in range(12)],
                *[text_update(c) for c in banner]]
        events, calls = await turn(relay_backend, monkeypatch, result(
            tokens=(100 * count, 50 * count, 20 * count, 10 * count), turns=count,
        ), rows=rows)
        meta = assert_rejected(events)
        assert meta["model_error"] == REASON and meta["billing_mode"] == "free"
        assert meta["assistant_text"] == "Checking files." + banner
        assert meta["input_tokens"] == 100 and meta["output_tokens"] == 20
        assert [method for method, _ in calls].count("session/prompt") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    "Example:" + BANNER, "> " + BANNER.strip(), '"' + BANNER.strip() + '"',
    "    " + BANNER.strip(), SIZE_LIMIT, "Example: " + SIZE_LIMIT,
    "```log" + BANNER + "```", BANNER + "Recovered.", "413 files read.",
    BANNER.replace("413", "429"), BANNER.replace("Maximum request body size", "Other number"),
    BANNER.strip() + " (recovered)", "⚠ request failed (code 413)", "",
])
async def test_only_standalone_final_assistant_segment_counts(backend_factory, monkeypatch, answer):
    events, _ = await turn(backend_factory(), monkeypatch, {**result(), "message": BANNER}, rows=[
        text_update(BANNER), TOOL, text_update(BANNER, thinking=True),
        text_update(answer[:10]), text_update(answer[10:]),
    ])
    assert ending(events).metadata["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["cancelled", "interrupt", "interrupted", "max_tokens", "refusal"])
async def test_explicit_stop_wins(backend_factory, monkeypatch, reason):
    events, _ = await turn(backend_factory(), monkeypatch,
                           {**result(reason=reason), "error": {"code": 413}}, rows=[text_update(BANNER)])
    assert ending(events).metadata["stop_reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    {"error": {"code": 413, "message": BODY}},
    {"errorMessage": SIZE_LIMIT},
    {"ok": False, "detail": SIZE_LIMIT.rstrip(".")},
    {"stopReason": "error", "error": {"message": SIZE_LIMIT}},
    acp.AcpSessionError(SIZE_LIMIT),
    {"ok": False, "detail": "HTTP 413 Payload Too Large: " + BODY},
    {"isError": True, "message": BANNER},
    {"status": "failed", "errorMessage": "request failed (code 413): " + BODY},
    {"stopReason": "HTTP 413: " + BODY},
    {"stopReason": "error", "response": {"statusCode": 413, "body": BODY}},
    {"stopReason": "error", "code": "413", "detail": BODY},
    acp.AcpRPCRejected(413), acp.AcpSessionError("HTTP 413: " + BODY),
])
async def test_prompt_failures_before_mux_projection(relay_backend, monkeypatch, failure):
    terminal = {**result(), **failure} if isinstance(failure, dict) else failure
    events, calls = await turn(relay_backend, monkeypatch, terminal, rows=[text_update("progress")])
    meta = assert_rejected(events)
    assert meta["assistant_text"] == "progress"
    assert [method for method, _ in calls].count("session/prompt") == 1
    if isinstance(failure, dict):
        assert meta["input_tokens"] == 100


@pytest.mark.asyncio
async def test_rpc_detail_classified_before_reader_discards_it(tmp_path):
    owner = acp.AcpProfile(tmp_path, relay_spec={"synthetic": True})
    stream = asyncio.StreamReader()
    owner.process = SimpleNamespace(stdout=stream)
    owner._pending[1] = asyncio.get_running_loop().create_future()
    owner._pending_sessions[1] = "test"
    owner.listeners["test"] = lambda _: None

    async def request(*args, **kwargs):
        return await owner._pending[1]

    owner.request = request
    error = {"code": -32000, "message": BODY, "data": {"httpStatus": 413}}
    stream.feed_data(json.dumps(dict(jsonrpc="2.0", id=1, error=error)).encode() + b"\n")
    reader = asyncio.create_task(owner._read())
    try:
        terminal = await asyncio.wait_for(acp.request_prompt(owner, {"sessionId": "test"}, relay=True), 1)
        assert terminal == {"stopReason": REASON}
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [
    {"stopReason": "end_turn"}, {"stopReason": "error", "error": {"code": 413, "message": BODY}},
    {"stopReason": REASON},
])
async def test_terminal_reattach_preserves_accounting_and_ack(relay_backend, terminal):
    async def attach(**kwargs):
        kwargs["on_attached"]({"state": "terminal"})
        if terminal["stopReason"] == "end_turn":
            yield text_update("Reading")
            yield TOOL
            yield text_update(BANNER[:17])
            yield text_update(BANNER[17:])
        yield MuxTurnEnd({**terminal, "accounting": {
            "input_tokens": 72, "output_tokens": 9, "accuracy": "reported",
        }})

    run = dict(appSessionId="worker", stepId="turn:0", sessionId="native", state="terminal")
    mux = relay_backend._mux = SimpleNamespace(
        home=relay_backend.home, connected=True, features=("attach", "listActive"), connect=AsyncMock(),
        list_active=AsyncMock(return_value={"runs": [run]}), attach_session=attach,
        ack_step=AsyncMock(return_value={"acked": True}),
    )
    attached = await relay_backend.reattach({"session_id": "worker", "turn_ref": "turn:0"})
    assert attached["reattached"]
    events = [event async for event in relay_backend.events()]
    meta = assert_rejected(events)
    assert meta["input_tokens"] == 72 and meta["output_tokens"] == 9
    mux.ack_step.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_legacy_hub_split_reply_or_rpc_failure(tmp_path, failure):
    async def completed(message):
        yield AgentEvent("text", "Reading")
        yield AgentEvent("tool_result", BANNER)
        if failure:
            raise hub.HubError("Hub MCP returned HTTP 413: " + BODY)
        yield AgentEvent("text", BANNER[:14])
        yield AgentEvent("text", BANNER[14:])

    backend = hub.HubBackend("hub-gemini-4-neon", str(tmp_path))
    backend._ssh = object()
    backend._turn_active = True
    backend._pending = "check"
    backend._run_turn = completed
    assert_rejected([event async for event in backend.events()])


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["ok", REASON])
async def test_workflow_no_schema_repair_or_raw_diagnostic(api, reason):
    api.streams = [[dict(id=1, type="text", content=BANNER),
                    dict(id=2, type="status", content=f"turn ended ({reason})", error=BODY)]]
    with pytest.raises(sdk.WorkflowError, match=REASON) as caught:
        await sdk.agent("check", model="worker", schema={"type": "object"})
    assert not caught.value.result.ok and caught.value.result.text == BANNER
    assert BODY not in str(caught.value) and len(api.delivery_ids) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True])
@pytest.mark.parametrize("mode", ["rpc", "result", "notification", "update_rpc", "split"])
async def test_stdio_relay_no_retry_or_recycle(tmp_path, monkeypatch, mux, mode):
    from tests.test_antigravity_acp import turn as stdio_turn
    from tests.test_relay_oauth_recovery_v1499 import relay

    error = BANNER if mode == "split" else "request failed (code 413): " + BODY
    async with relay(tmp_path, monkeypatch, mode=mode, mux=mux, error=error) as (backend, trace):
        events = await stdio_turn(backend(), "read")
        assert_rejected(events)
        assert [method for method, *_ in trace()].count("session/prompt") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reattach", [False, True])
async def test_failed_legacy_run_no_work_no_resend(tmp_path, monkeypatch, reattach):
    from app import hub_pool, hub_workspace as hw
    from tests.test_hub_active_run_reattach import _make_state, _fake_ssh

    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hw, "known_secret_values", lambda *_: [])
    monkeypatch.setattr(hw, "plan_upload", lambda *_: hw.UploadPlan(manifest={}, total_bytes=0, skipped=[]))
    monkeypatch.setattr(hw, "read_hub_turn_usage", AsyncMock(return_value=None))
    monkeypatch.setattr(hub, "archive_for_worktree", AsyncMock(return_value=[]))
    monkeypatch.setattr(hub_pool, "get_hub_pool", AsyncMock(return_value={
        "available": True, "providers": {"antigravity": {"usable": 1, "accounts": 1, "threshold_pct": 100}},
    }))
    state = _make_state(tmp_path)
    calls = []

    async def call(name, args):
        calls.append(name)
        if name == "t3_thread_send":
            assert calls.count(name) == 1
            return {"runId": "run"}
        if name == "t3_thread_wait":
            return {"status": "failed", "error": {"code": 413, "message": BODY + " 429"}}
        assert name == "t3_thread_read"
        return {"items": []}

    async def sync(*args):
        backend._sync_no_work = True
        return "synced"

    backend = hub.HubBackend("hub-gemini-4-neon", state.worktree, paths=["a.txt"])
    backend._ssh = _fake_ssh()
    backend._mc = SimpleNamespace(tool_call=call)
    backend._state = state
    backend._provision = AsyncMock(return_value=[])
    backend._sync_back = sync
    if reattach:
        backend._turn_active = True
        backend._reattach_context = dict(run_id="run", turn_id="turn", ws_id=state.ws_id)
    else:
        await backend.send("read")
    events = [event async for event in backend.events()]
    assert_rejected(events)
    assert calls.count("t3_thread_send") == int(not reattach)
    assert any(event.content == "synced" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["http", "rpc", "tool"])
async def test_hub_client_never_exposes_body_or_relaunches(kind, tmp_path):
    import httpx
    from tests.test_backend_hub import _ready_client

    calls = []

    def handler(request):
        frame = json.loads(request.content)
        calls.append(frame["params"]["name"])
        if kind == "http":
            return httpx.Response(413, text=BODY)
        error = {"code": -32603, "message": BODY, "data": {"httpStatus": 413}}
        if kind == "rpc":
            return httpx.Response(200, json=dict(id=frame["id"], error=error))
        return httpx.Response(200, json=dict(id=frame["id"], result={
            "isError": True, "structuredContent": error, "content": [{"text": BODY}],
        }))

    backend = hub.HubBackend("hub-gemini-4-neon", str(tmp_path))
    state = SimpleNamespace(thread_id="thread", ws_id="ws", project_id="project")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        with pytest.raises(hub.HubError, match="413") as exc:
            await backend._start(_ready_client(transport), state, "hello")
    assert BODY not in str(exc.value)
    assert calls == ["t3_thread_send"]


def test_size_errors_do_not_signal_an_outage():
    assert not acp.is_acp_error_banner(BANNER)
    assert not acp.is_request_too_large(error={"usage": {"input_tokens": 413}, "message": "413 files"})
    assert not acp.is_request_too_large(error={"error": "Example: " + SIZE_LIMIT})


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, "malformed", [], {"type": "text", "text": None},
                                     {"type": "image", "data": "synthetic", "text": BANNER}])
async def test_notification_recovery_ignores_invalid_message_content(relay_backend, monkeypatch, content):
    rows = [{"sessionUpdate": "error", "message": SIZE_LIMIT},
            {"sessionUpdate": "agent_message_chunk", "content": content}, text_update("Recovered")]
    events, _ = await turn(relay_backend, monkeypatch, result(), rows=rows)
    assert ending(events).metadata["ok"] is True
    assert ending(events).metadata["assistant_text"] == "Recovered"


@pytest.mark.asyncio
async def test_local_interrupt_during_rejection_wins(backend_factory, monkeypatch):
    backend = backend_factory()
    events, _ = await turn(backend, monkeypatch, {**result(), "error": SIZE_LIMIT},
                           rows=[text_update(BANNER)], after_updates=lambda: backend._task.cancel())
    assert ending(events).metadata["stop_reason"] == "interrupt"


@pytest.mark.asyncio
async def test_banner_keeps_terminal_classification_when_mux_already_acked_text():
    delivered = []
    owner = SimpleNamespace(listeners={"test": delivered.append})

    async def request(method, params):
        for row in (text_update("progress"), TOOL, text_update(BANNER[:5]), text_update(BANNER[5:])):
            owner.listeners["test"](row)
        return result()

    owner.request = request
    terminal = await acp.request_prompt(owner, {"sessionId": "test"}, relay=False)
    assert terminal["stopReason"] == REASON
    assert terminal["usage"] == result()["usage"] and len(delivered) == 4
    assert owner.listeners["test"] == delivered.append


def test_workflow_http_413_does_not_log_body():
    import httpx

    with pytest.raises(sdk.WorkflowError, match=REASON) as caught:
        sdk._check(httpx.Response(413, text=BODY))
    assert BODY not in str(caught.value)
