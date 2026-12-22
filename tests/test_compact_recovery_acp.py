"""Scratch and ordinary turns sharing one offline ACP transport."""
import uuid
from unittest.mock import Mock

import pytest

from app import antigravity_acp as acp, native_voice
from app.mcp_proof import ACP_MCP_TOKEN_ENV
from tests.test_antigravity_acp import end, turn
from tests.test_relay_oauth_recovery_v1499 import relay


@pytest.fixture
def native_frames(monkeypatch):
    """Observe the final request after ACP applies its default schedule exclusion."""
    setup, prompts, grants = [], [], []
    write = acp.AcpProfile._write

    async def capture(owner, frame, **kwargs):
        if frame.get("method") in {"session/new", "session/resume"}:
            owner.capabilities["promptCapabilities"] = {"audio": True}
            setup.append(frame["params"])
        await write(owner, frame, **kwargs)
        if frame.get("method") == "session/prompt":
            prompts.append(frame["params"])
            grants.append(dict(owner.active_orchestra_mcp_sessions))

    monkeypatch.setattr(acp.AcpProfile, "_write", capture)
    audio = Mock(return_value=[])
    monkeypatch.setattr(native_voice, "build_inline_audio_blocks", audio)
    return setup, prompts, grants, audio


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True], ids=["direct", "mux-v2"])
async def test_recovery_restricts_only_its_native_session(tmp_path, monkeypatch, mux, native_frames):
    setup, prompts, grants, audio = native_frames
    async with relay(tmp_path, monkeypatch, mux=mux) as (backend, trace):
        scratch = backend()
        scratch.app_session_id = "compact-recovery-" + uuid.uuid4().hex
        scratch.mcp_servers.clear()
        assert end(await turn(scratch, "warm")).metadata["ok"]
        audio.assert_not_called()
        assert all(block["type"] == "text" for block in prompts[0]["prompt"])
        params, = setup
        assert set(params) == {"cwd", "mcpServers", "_meta"}
        assert params["cwd"] == str(tmp_path)
        assert params["mcpServers"] == []
        disabled = params["_meta"]["antigravity"]["disabledTools"]
        assert set(disabled) == {
            "agent", "browser_subagent", "call_mcp_tool", "edit_file", "execute_shell_command",
            "find_by_name", "generate_image", "grep_search", "list_dir", "list_resources",
            "read_file", "read_resource", "read_url_content", "replace", "run_command",
            "run_workflow", "schedule", "search_web", "send_message", "subagent", "swarm",
            "view_file", "write_file", "manage_task", "write_to_file", "replace_file_content",
            "multi_replace_file_content",
        }
        assert disabled.count("schedule") == 1

        ordinary = backend()
        assert end(await turn(ordinary, "warm")).metadata["ok"]
        audio.assert_called_once()
        assert [method for method, *_ in trace()].count("session/new") == 2
        assert all(method != "session/resume" for method, *_ in trace())
        assert setup[1]["_meta"] == {"antigravity": {"disabledTools": ["schedule"]}}
        server, = setup[1]["mcpServers"]
        token = next(item["value"] for item in server["env"] if item["name"] == ACP_MCP_TOKEN_ENV)
        assert token and grants[1] == {ordinary.app_session_id: token}
        assert not acp.orchestra_mcp_turn_active(ordinary.app_session_id, token)


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True], ids=["direct", "mux-v2"])
async def test_internal_retry_keeps_restrictions_and_foreign_resume_fails(tmp_path, monkeypatch, mux, native_frames):
    setup, _, _, audio = native_frames
    async with relay(tmp_path, monkeypatch, mux=mux, mode="rpc") as (backend, trace):
        scratch = backend()
        scratch.app_session_id = "compact-recovery-" + uuid.uuid4().hex
        scratch.mcp_servers.clear()
        # A first-prompt relay rejection triggers one internal resume on a new transport.
        assert end(await turn(scratch, "retry")).metadata["ok"]
        audio.assert_not_called()
        created, resumed = setup
        assert "read_file" in created["_meta"]["antigravity"]["disabledTools"]
        assert resumed == {**created, "sessionId": scratch.session_id}
        await scratch.disconnect()

        other = backend()
        other.session_id = scratch.session_id
        assert not end(await turn(other, "warm")).metadata["ok"]
        assert len(setup) == 2
        assert [method for method, *_ in trace()].count("session/prompt") == 2


@pytest.mark.parametrize("session_id", [
    "", None, "compact-recovery-", "compact-recovery-" + "0" * 31,
    "compact-recovery-" + "0" * 33, "compact-recovery-" + "A" * 32,
    "compact-recovery-" + "x" * 32, "other-compact-recovery-" + "a" * 32,
    "compact-recovery-" + "a" * 32 + "\n",
])
def test_unrelated_ids_are_not_scratch_sessions(session_id):
    assert not acp.is_compact_recovery_session(session_id)
