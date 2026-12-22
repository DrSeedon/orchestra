"""Recovered compact ACK and its first ordinary turn over offline ACP stdio."""
from unittest.mock import AsyncMock

import pytest

from app import antigravity_acp as acp, native_requests
from app.mcp_proof import ACP_MCP_TOKEN_ENV
from tests.test_antigravity_acp import end, owner_message, turn
from tests.test_compact_recovery_acp import native_frames
from tests.test_relay_oauth_recovery_v1499 import relay


@pytest.mark.asyncio
@pytest.mark.parametrize("with_mcp,reconnect", [(False, False), (True, False), (True, True)])
async def test_ack_restores_same_native_session(tmp_path, monkeypatch, native_frames, with_mcp, reconnect):
    setup, prompts, grants, audio = native_frames
    async with relay(tmp_path, monkeypatch) as (backend, trace):
        candidate = backend()
        candidate.system_prompt = "synthetic role"
        app_id = candidate.app_session_id
        if not with_mcp:
            candidate.mcp_servers.clear()
        if reconnect:
            # The prior server may still be mounted on the shared ACP profile.
            prior = backend()
            prior.app_session_id = app_id
            prior.mcp_servers = candidate.mcp_servers
            assert end(await turn(prior, "warm")).metadata["ok"]
            old_server, = setup.pop()["mcpServers"]
            old_token = grants.pop()[app_id]
            prompts.clear()
            audio.reset_mock()

        candidate.set_compact_ack(True)
        assert end(await turn(candidate, "warm")).metadata["ok"]
        sid = candidate.session_id
        owner = candidate._owner
        assert candidate.app_session_id == app_id
        assert not owner.active_orchestra_mcp_sessions
        assert sid not in owner.orchestra_mcp_registrations
        assert grants == [{app_id: ""}]
        assert prompts == [{"sessionId": sid, "prompt": [{"type": "text", "text": "warm"}]}]
        audio.assert_not_called()
        created, = setup
        assert created["mcpServers"] == []
        disabled = created["_meta"]["antigravity"]["disabledTools"]
        assert {"ask_question", "read_file", "run_command", "call_mcp_tool", "schedule"} <= set(disabled)
        proof = native_requests.acp_mcp_credential(owner, sid, app_id)
        assert not proof.legacy_proof and proof.replacement == reconnect
        candidate.set_compact_ack(False)
        if reconnect:
            assert proof.token != old_token
            await owner.close("synthetic transport loss")

        assert end(await turn(candidate, "warm")).metadata["ok"]
        assert candidate.session_id == sid
        resumed = setup[1]
        assert resumed["sessionId"] == sid
        assert resumed["_meta"] == {"antigravity": {"disabledTools": ["schedule"]}}
        text = "\n".join(block["text"] for block in prompts[1]["prompt"])
        assert "synthetic role" in text and str(tmp_path) in text
        audio.assert_called_once()
        if with_mcp:
            server, = resumed["mcpServers"]
            assert server["name"] in text
            assert {"name": ACP_MCP_TOKEN_ENV, "value": proof.token} in server["env"]
            assert grants[1] == {app_id: proof.token}
            if reconnect:
                assert server["name"] != old_server["name"]
        else:
            assert resumed["mcpServers"] == [] and grants[1] == {app_id: ""}
        assert not owner.active_orchestra_mcp_sessions
        assert end(await turn(candidate, "warm")).metadata["ok"]
        assert len(setup) == 2 and prompts[2] == prompts[0]
        assert all(method != "session/close" for method, *_ in trace())


@pytest.mark.asyncio
async def test_new_adapter_restores_ack_once_without_mcp(tmp_path, monkeypatch, native_frames):
    setup, prompts, _, _ = native_frames
    async with relay(tmp_path, monkeypatch) as (backend, _):
        candidate = backend()
        candidate.mcp_servers.clear()
        candidate.set_compact_ack(True)
        assert end(await turn(candidate, "warm")).metadata["ok"]
        candidate.set_compact_ack(False)
        await candidate.disconnect()

        resumed = backend()
        resumed.mcp_servers.clear()
        resumed.app_session_id = candidate.app_session_id
        resumed.session_id = candidate.session_id
        resumed.system_prompt = "restored role"
        assert end(await turn(resumed, "warm")).metadata["ok"]
        assert any("restored role" in block["text"] for block in prompts[1]["prompt"])
        assert setup[1]["sessionId"] == candidate.session_id
        resumed.cwd = str(tmp_path / "bin")
        assert end(await turn(resumed, "warm")).metadata["ok"]
        assert len(setup) == 2  # Ordinary empty-MCP turns still reuse the session.


@pytest.mark.asyncio
async def test_ack_permission_cancelled_even_with_auto_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_AUTO_APPROVE", "1")
    replies = []
    write = acp.AcpProfile._write

    async def probe(owner, frame, **kwargs):
        if frame.get("id") == "permission-probe":
            replies.append(frame["result"]["outcome"]["outcome"])
            return
        if frame.get("method") == "session/prompt":
            await owner._permission("permission-probe", {
                "sessionId": frame["params"]["sessionId"], "toolCall": {"toolCallId": "run_command"},
                "options": [{"kind": "allow_once", "optionId": "yes"}],
            })
        await write(owner, frame, **kwargs)

    monkeypatch.setattr(acp.AcpProfile, "_write", probe)
    async with relay(tmp_path, monkeypatch) as (backend, _):
        candidate = backend()
        candidate.set_compact_ack(True)
        assert end(await turn(candidate, "warm")).metadata["ok"]
        candidate.set_compact_ack(False)
        assert end(await turn(candidate, "warm")).metadata["ok"]
        assert replies == ["cancelled", "selected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_ack_rejection_cleans_up_without_unchecked_replay(tmp_path, monkeypatch, native_frames, stale):
    setup, _, _, _ = native_frames
    async with relay(tmp_path, monkeypatch) as (backend, trace):
        candidate = backend()
        candidate.set_compact_ack(True)
        guard = AsyncMock(side_effect=ValueError("stale") if stale else None)
        await candidate.send(owner_message("reject"), before_submit=guard)
        events = [event async for event in candidate.events()]
        await candidate._task
        assert not end(events).metadata["ok"]
        guard.assert_awaited_once()
        assert sum(method == "session/prompt" for method, *_ in trace()) == int(not stale)
        owner = candidate._owner
        sid = candidate.session_id
        assert not owner.listeners and not owner.permission_handlers
        assert not owner.active_orchestra_mcp_sessions and not owner.orchestra_mcp_registrations
        assert not owner.session_lock(sid).locked()
        other = backend()
        other.session_id = sid
        assert not end(await turn(other, "warm")).metadata["ok"]
        assert len(setup) == 1
        await candidate.release_native_session(sid)
        assert sid not in owner.sessions and sid not in owner.mux_config_hashes


@pytest.mark.asyncio
async def test_mux_ack_omits_hints_and_audio_but_preserves_lease(tmp_path, monkeypatch, native_frames):
    setup, prompts, grants, audio = native_frames
    async with relay(tmp_path, monkeypatch, mux=True) as (backend, _):
        candidate = backend()
        candidate.system_prompt = "synthetic role"
        candidate.set_compact_ack(True)
        assert end(await turn(candidate, "warm")).metadata["ok"]
        audio.assert_not_called()
        assert prompts[0]["prompt"] == [{"type": "text", "text": "warm"}]
        candidate.set_compact_ack(False)
        assert end(await turn(candidate, "warm")).metadata["ok"]
        created, = setup
        assert created["_meta"] == {"antigravity": {"disabledTools": ["schedule"]}}
        server, = created["mcpServers"]
        assert grants[0] == grants[1] and grants[0][candidate.app_session_id]
        text = "\n".join(block["text"] for block in prompts[1]["prompt"])
        assert server["name"] in text and "synthetic role" in text
        audio.assert_called_once()
