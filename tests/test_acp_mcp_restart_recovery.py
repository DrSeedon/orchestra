"""Offline native ACP peer that ACKs a resume before MCP discovery finishes."""

import asyncio
import json
import sys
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
@pytest.mark.parametrize("native", [
    {"agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.25"}},
    {"agentCapabilities": {"_meta": {"antigravity": {"tier": True}}}},
])
async def test_catalog_follows_initialized_peer_across_restarts(tmp_path, monkeypatch, native):
    """Same command and registration, different ACP implementations."""
    monkeypatch.setattr("app.native_requests.profile_epoch", lambda home: "offline")
    monkeypatch.setattr("app.backend_antigravity.relay_cli_environment", lambda home, spec: {"HOME": str(home)})
    binary = tmp_path / "peer"
    binary.write_text(f"#!{sys.executable}\n" + """
import json, sys
from pathlib import Path
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    result = json.loads(Path("hello").read_text()) if method == "initialize" else {}
    if method == "session/prompt":
        with Path("submitted").open("a") as out:
            print(method, file=out)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""")
    binary.chmod(0o700)
    owner = acp.AcpProfile(tmp_path, relay_spec={"binary_path": str(binary), "gateway_url": "offline"})
    owner.mcp_ready_timeout = 0
    hello = {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"resume": {}}}}
    for count, fields in enumerate((native, {}), 1):
        (tmp_path / "hello").write_text(json.dumps({**hello, **fields}))
        try:
            await owner.start()
            await attach(owner)
            if fields:
                with pytest.raises(acp.AcpMcpNotReady):
                    await owner.request("session/prompt", PARAMS)
                assert not (tmp_path / "submitted").exists()
                await attach(owner)
                publish(owner.home)
            await asyncio.wait_for(owner.request("session/prompt", PARAMS), 2)
            assert (tmp_path / "submitted").read_text().splitlines() == ["session/prompt"] * count
        finally:
            await owner.close("restart")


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


@pytest.mark.asyncio
async def test_mcp_startup_timeout_default_and_override(tmp_path, monkeypatch):
    monkeypatch.setattr("app.native_requests.profile_epoch", lambda home: "offline")
    monkeypatch.delenv("ANTIGRAVITY_MCP_READY_TIMEOUT", raising=False)
    assert acp.AcpProfile(tmp_path).mcp_ready_timeout == 3.0
    monkeypatch.setenv("ANTIGRAVITY_MCP_READY_TIMEOUT", "0.125")
    assert acp.AcpProfile(tmp_path).mcp_ready_timeout == 0.125
