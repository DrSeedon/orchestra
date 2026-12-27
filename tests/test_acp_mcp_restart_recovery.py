"""Offline native ACP peer that ACKs a resume before MCP discovery finishes."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import antigravity_acp as acp

SERVER = "orchestra_0123456789ab"
SID = "native-session"
PARAMS = {"sessionId": SID, "prompt": [{"type": "text", "text": "first turn"}]}


def registration():
    return {
        "name": SERVER, "command": "python",
        "args": ["-m", "app.mcp_stdio", "--require-active-acp-turn"],
        "env": [],
    }


def publish(home, server=SERVER, tool="search_logs"):
    directory = home / ".gemini" / "antigravity-acp" / "mcp" / server
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{tool}.json"
    path.write_text(json.dumps({"name": tool, "parameters": {"type": "object"}}))
    return path


@pytest_asyncio.fixture
async def peer(tmp_path, monkeypatch):
    monkeypatch.setattr("app.native_requests.profile_epoch", lambda home: "offline")
    owner = acp.AcpProfile(tmp_path)
    owner._prompt_start_interval = 0
    owner.mcp_ready_timeout = 0.25
    writes = []

    async def write(message, *, before_write, on_written, on_started):
        if before_write:
            await before_write()
        on_started()
        writes.append(message["method"])
        if on_written:
            on_written()
        owner._pending[message["id"]].set_result({"sessionId": SID})

    owner._write = write
    return owner, writes


async def attach(owner, method="session/resume", servers=None):
    params = {"cwd": str(owner.home), "mcpServers": [registration()] if servers is None else servers}
    if method != "session/new":
        params["sessionId"] = SID
    await owner.request(method, params)
    owner.mux_config_hashes[SID] = b"prepared"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume"])
async def test_cold_ack_waits_for_current_native_catalog(peer, method):
    owner, writes = peer
    publish(owner.home)  # Previous process left a perfectly valid catalog.
    await attach(owner, method)
    publish(owner.home, "orchestra_abcdef012345")
    owner._note_prompt_activity(SID, "session/update", {
        "update": {"sessionUpdate": "available_commands_update", "availableCommands": [{"name": "help"}]}
    })
    hook = AsyncMock()
    pending = asyncio.create_task(owner.request("session/prompt", PARAMS, before_write=hook))
    await asyncio.sleep(0)
    try:
        assert writes == [method]
        hook.assert_not_awaited()
        publish(owner.home, tool="task_create")
        await asyncio.wait_for(pending, 2)
        assert writes == [method, "session/prompt"]
        hook.assert_awaited_once()
        await owner.request("session/prompt", PARAMS)
        assert writes.count("session/prompt") == 2
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_preload_timeout_never_submits_and_resume_recovers(peer):
    owner, writes = peer
    owner.mcp_ready_timeout = 0.02
    await attach(owner)
    publish(owner.home).write_text('{"name":')
    hook = AsyncMock()
    with pytest.raises(acp.AcpSessionError, match="MCP"):
        await owner.request("session/prompt", PARAMS, before_write=hook)
    hook.assert_not_awaited()
    assert SID not in owner.mux_config_hashes
    assert not owner._pending and not owner.uncertain_sessions
    await attach(owner)
    publish(owner.home, tool="send_files")
    await owner.request("session/prompt", PARAMS, before_write=hook)
    hook.assert_awaited_once()
    assert writes == ["session/resume", "session/resume", "session/prompt"]


@pytest.mark.asyncio
async def test_unknown_registered_tool_invalidates_only_its_session_without_replay(peer):
    owner, writes = peer
    await attach(owner)
    publish(owner.home)
    await owner.request("session/prompt", PARAMS)
    owner.mux_config_hashes["other"] = b"live"

    def failure(tool):
        owner._note_prompt_activity(SID, "session/update", {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "id", "status": "failed",
            "rawOutput": f'unknown tool: "mcp_{SERVER}_{tool}" — check spelling',
        }})

    failure("invented")
    assert SID in owner.mux_config_hashes
    failure("search_logs")
    assert owner.mux_config_hashes == {"other": b"live"}
    with pytest.raises(acp.AcpSessionError, match="MCP"):
        await owner.request("session/prompt", PARAMS)
    assert writes.count("session/prompt") == 1
    await attach(owner)
    publish(owner.home, tool="send_files")
    await owner.request("session/prompt", PARAMS)
    assert writes.count("session/prompt") == 2


@pytest.mark.asyncio
async def test_foreign_stdio_session_does_not_require_orchestra(peer):
    owner, writes = peer
    await attach(owner, servers=[{"name": "other", "command": "external", "args": []}])
    await owner.request("session/prompt", PARAMS)
    assert writes == ["session/resume", "session/prompt"]


def test_stdio_catalog_loads_without_optional_skill_and_job_helpers():
    import subprocess
    import sys

    code = """
import asyncio, sys
from app import mcp_stdio
tools = asyncio.run(mcp_stdio.mcp.list_tools())
assert {"task_create", "search_logs", "orchestra_tool_call", "send_files"} <= {t.name for t in tools}
assert "app.bg_progress" not in sys.modules
assert "app.mcp_skills" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", code], check=True,
                   env={"ORCHESTRA_ROLE": "orchestrator", "ORCHESTRA_MCP_COMPACT": "1"}, timeout=30)
