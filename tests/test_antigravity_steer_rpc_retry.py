"""Offline ACP wire tests for definitive refusals immediately after a live steer."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app import antigravity_acp as acp, backend_antigravity as agy, provider_safety
from app.events import InjectedMessage
from tests.test_antigravity_acp_steer import USER, _make_backend
from tests.test_antigravity_replay_v1346 import ReplayProcess, assert_protocol, collect_turn

pytestmark = pytest.mark.asyncio
SID = "sid-1"
PROMPT = "session/prompt"
PARAMS = {"sessionId": SID, "prompt": [{"type": "text", "text": "synthetic instruction"}]}
MARKER = "synthetic-sensitive-marker"
REJECTED = "ACP RPC rejected; operator recovery required"


class Peer(ReplayProcess):
    """Reject the first N writes before accepting a single user input."""

    rejects = 1
    code = -32603
    detail = ""
    activity = None
    hold_first = False

    def __init__(self):
        super().__init__()
        self.accepted = []
        self.rejected = asyncio.Event()

    @property
    def prompts(self):
        return [w for w in self.writes if w.get("method") == PROMPT]

    def frame(self, **fields):
        self.feed({"frame": {"jsonrpc": "2.0", **fields}})

    def update(self, kind, text=""):
        self.frame(method="session/update", params={"sessionId": SID, "update": {
            "sessionUpdate": kind, "content": {"type": "text", "text": text},
        }})

    def write(self, payload):
        super().write(payload)
        request = self.writes[-1]
        method = request.get("method")
        if method == "session/cancel":
            self.frame(id=self.prompts[0]["id"], result={"stopReason": "cancelled"})
        elif method == PROMPT:
            if self.hold_first and len(self.prompts) == 1:
                self.update("agent_thought_chunk", "working")
                return
            if self.rejects:
                self.rejects -= 1
                if self.activity == "permission":
                    self.frame(id="permission", method="session/request_permission", params={"sessionId": SID})
                elif self.activity:
                    self.update(self.activity, "request failed:")
                self.frame(id=request["id"], error={"code": self.code, "message": self.detail + " " + MARKER})
                self.rejected.set()
            else:
                self.accepted.append(request["params"]["prompt"])
                self.update("agent_message_chunk", "done")
                self.frame(id=request["id"], result={"stopReason": "end_turn"})

    async def drain(self):
        # Reader can see all frames before _write returns and arms the watchdog.
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_REJECT_RETRIES", "2")
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_REJECT_BACKOFF_S", "0")
    monkeypatch.setenv("ANTIGRAVITY_PROMPT_START_INTERVAL", "0")
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(provider_safety, "record_provider_activity", Mock())
    monkeypatch.setattr(agy, "_trip_antigravity_circuit_breaker", Mock())
    monkeypatch.setattr(acp.os, "killpg", Mock())
    owner = acp.AcpProfile(tmp_path)
    owner.process = Peer()
    owner._reader = asyncio.create_task(owner._read())
    owner.listeners[SID] = Mock()
    try:
        yield owner
    finally:
        await owner.close("test complete")


def assert_clean(owner):
    assert not owner._pending and not owner._pending_sessions
    assert not owner._pending_methods and not owner._pending_steered
    assert not owner._started_prompts and not owner._prompt_deadlines
    assert not owner._steer_retries
    assert not owner.uncertain_sessions and not owner._late_prompts


@pytest.mark.parametrize("rejects", [1, 2])
async def test_retry_owns_one_submission(profile, caplog, rejects):
    peer = profile.process
    peer.rejects = rejects
    before, written = AsyncMock(), Mock()
    result = await profile.request(PROMPT, PARAMS, steered=True, before_write=before, on_written=written)
    assert result == {"stopReason": "end_turn"}
    assert len({p["id"] for p in peer.prompts}) == rejects + 1
    assert all(p["params"] == PARAMS for p in peer.prompts)
    assert peer.accepted == [PARAMS["prompt"]]
    before.assert_awaited_once_with()
    written.assert_called_once_with()
    assert_clean(profile)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert sum("steered=True" in w and "kind=AcpRPCRejected" in w for w in warnings) == rejects
    assert sum("max_retries=2" in w and "delay_s=" in w for w in warnings) == rejects
    assert all(field in caplog.text for field in (
        "method=session/prompt", "rpc_code=-32603", "sid_hash=" + acp._sid_hash(SID), "relay=False", "req_id=1",
    ))
    assert not any(value in caplog.text for value in (MARKER, SID, "synthetic instruction"))


@pytest.mark.parametrize("relay,exhausted", [(False, False), (True, False), (False, True)])
async def test_live_steer(profile, caplog, relay, exhausted):
    peer = profile.process
    peer.hold_first = True
    peer.rejects = 3 if exhausted else 2
    profile.sessions.add(SID)
    backend = _make_backend(profile)
    profile.remember_model_state(SID, {"models": {
        "currentModelId": backend.model, "availableModels": [{"modelId": backend.model}],
    }})
    if relay:
        backend._relay_spec = profile.relay_spec = {"mode": "test"}
    before, written = AsyncMock(), Mock()
    async with asyncio.timeout(3):
        await backend.send(InjectedMessage("initial", USER, "first"))
        await backend.wait_for_submission()
        await backend.send(InjectedMessage("redirect", USER, "second"), before_submit=before, on_submitted=written)
        events = await collect_turn(backend)
    assert [w["method"] for w in peer.writes] == [PROMPT, "session/cancel", PROMPT, PROMPT, PROMPT]
    assert all(w["params"]["sessionId"] == SID for w in peer.writes)
    before.assert_awaited_once_with()
    written.assert_called_once_with()
    assert MARKER not in caplog.text + repr(events)
    assert not profile._relay_prompts and SID not in profile.listeners
    assert_clean(profile)
    if exhausted:
        assert_protocol(events, REJECTED)
        assert any(r.name == agy.__name__ and all(field in r.getMessage() for field in (
            "session=" + acp._sid_hash(SID), "exc_type=AcpRPCRejected", "method=session/prompt",
            "rpc_code=-32603", "external=False", "relay=False",
        )) for r in caplog.records)
    else:
        assert peer.accepted == [[{"type": "text", "text": "redirect"}]]
        assert events[-1].metadata["ok"] and events[-1].metadata["assistant_text"] == "done"
        assert f"relay={relay}" in caplog.text


@pytest.mark.parametrize("steered,attempts", [(True, 3), (False, 1)])
async def test_terminal_rejection(profile, caplog, steered, attempts):
    peer = profile.process
    peer.rejects = 10
    with pytest.raises(acp.AcpRPCRejected) as caught:
        await profile.request(PROMPT, PARAMS, steered=steered)
    assert len(peer.prompts) == attempts
    assert str(caught.value) == REJECTED
    assert caught.value.code == -32603 and caught.value.method == PROMPT
    assert f"steered={steered}" in caplog.text and MARKER not in caplog.text
    assert_clean(profile)


@pytest.mark.parametrize("code,detail,relay,expected", [
    (413, "", False, acp.AcpRPCRejected),
    (-32600, "", False, acp.AcpRPCRejected),
    (-32601, "", False, acp.AcpRPCRejected),
    (-32602, "", False, acp.AcpRPCRejected),
    (-32603, "Individual quota reached. Resets in 1h.", True, acp.AcpQuotaCooldownError),
    (-32603, "token refresh after HTTP 401 failed", True, acp.AcpRelayOAuthError),
    (-32603, "account has been disabled", False, acp.AcpAccountDisabledError),
])
async def test_non_retryable(profile, caplog, code, detail, relay, expected):
    peer = profile.process
    peer.code, peer.detail = code, detail
    if relay:
        profile.relay_spec = {"mode": "test"}
    with pytest.raises(expected) as caught:
        if relay:
            await profile.relay_prompt(PARAMS, steered=True)
        else:
            await profile.request(PROMPT, PARAMS, steered=True)
    assert type(caught.value) is expected
    assert caught.value.method == PROMPT
    assert len(peer.prompts) == 1
    assert f"kind={expected.__name__}" in caplog.text and f"rpc_code={code}" in caplog.text
    assert MARKER not in caplog.text + getattr(caught.value, "raw_error", "")


@pytest.mark.parametrize("kind", [
    "agent_message_chunk", "agent_thought_chunk", "tool_call", "permission", "usage_update",
])
async def test_activity_before_drain_prevents_retry(profile, kind):
    profile.process.activity = kind
    profile.relay_spec = {"mode": "test"}
    with pytest.raises(acp.AcpRPCRejected):
        await profile.relay_prompt(PARAMS, steered=True)
    assert len(profile.process.prompts) == 1


async def test_cancel_during_backoff(profile, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_REJECT_BACKOFF_S", "3")
    task = asyncio.create_task(profile.request(PROMPT, PARAMS, steered=True))
    await asyncio.wait_for(profile.process.rejected.wait(), 1)
    await asyncio.sleep(.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(profile.process.prompts) == 1
    assert_clean(profile)


async def test_no_retry_past_prompt_deadline(profile, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_REJECT_BACKOFF_S", "1")
    with pytest.raises(acp.AcpRPCRejected):
        await profile.request(PROMPT, PARAMS, steered=True, prompt_deadline=profile.loop.time() + .05)
    assert len(profile.process.prompts) == 1


@pytest.mark.parametrize("change", [
    "generation", "uncertain", "shutdown", "permanent", "failure", "late_update", "cancel",
])
async def test_recheck_before_rewrite(profile, monkeypatch, change):
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_REJECT_BACKOFF_S", ".05")
    peer = profile.process
    task = asyncio.create_task(profile.request(PROMPT, PARAMS, steered=True))
    await asyncio.wait_for(peer.rejected.wait(), 1)
    await asyncio.sleep(.01)
    if change == "generation":
        profile.transport_generation = "replacement"
    elif change == "uncertain":
        profile.uncertain_sessions.add(SID)
    elif change == "shutdown":
        profile._shutdown = True
    elif change == "permanent":
        profile._permanent_failure = True
    elif change == "failure":
        profile.failure = "closed"
    elif change == "cancel":
        await profile.notify("session/cancel", {"sessionId": SID})
    else:
        peer.update("usage_update")
    with pytest.raises(acp.AcpRPCRejected):
        await task
    assert len(peer.prompts) == 1


async def test_admission_failure_is_not_an_rpc_response(profile):
    before = AsyncMock(side_effect=acp.AcpRPCRejected(-32603, method=PROMPT))
    with pytest.raises(acp.AcpRPCRejected):
        await profile.request(PROMPT, PARAMS, steered=True, before_write=before)
    before.assert_awaited_once_with()
    assert not profile.process.prompts
    assert_clean(profile)


async def test_recheck_provider_admission_on_retry(profile, monkeypatch):
    def disable():
        monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "antigravity")

    with pytest.raises(acp.AcpSessionError, match="no prompt submission"):
        await profile.request(PROMPT, PARAMS, steered=True, on_written=disable)
    assert len(profile.process.prompts) == 1
    assert_clean(profile)
