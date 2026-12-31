"""Offline publication and recovery for disambiguated native ACP mounts."""

import json
import re

import pytest

from app import antigravity_acp as acp

SERVER = "orchestra_0123456789ab"
MOUNT = SERVER + "_99e879f1"
SIBLING = "orchestra_abcdef012345_12345678"


def root(home):
    return home / ".gemini" / "antigravity-acp" / "mcp"


def publish(home, server, tool="send_message"):
    directory = root(home) / server
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{tool}.json"
    path.write_text(json.dumps({"name": tool, "parameters": {"type": "object"}}))
    return path


def unknown(server, tool="send_message"):
    return {"rawOutput": f'unknown tool: "mcp_{server}_{tool}" — check spelling'}


def test_fresh_mount_among_stale_catalogs(tmp_path):
    publish(tmp_path, SERVER)
    old = publish(tmp_path, SERVER + "_deadbeef")
    catalog = acp._McpCatalog(tmp_path, SERVER)
    assert not catalog.published()
    fresh = publish(tmp_path, MOUNT)
    assert catalog.published()
    assert catalog.witness[0] == fresh
    assert catalog.published()
    assert not catalog.rejected(unknown(old.parent.name))


@pytest.mark.parametrize("name", [SERVER, SERVER + "_deadbeef"])
def test_changed_schema_in_existing_mount(tmp_path, name):
    path = publish(tmp_path, name)
    catalog = acp._McpCatalog(tmp_path, SERVER)
    assert not catalog.published()
    path.write_text('{"name":"other","parameters":{}}')
    assert not catalog.published()
    path.write_text('{"name":"send_message","parameters":{}}')
    assert catalog.published()
    assert catalog.rejected(unknown(name))


def test_exact_mount_names_and_known_tools_only(tmp_path):
    catalog = acp._McpCatalog(tmp_path, SERVER)
    for name in (SIBLING, SERVER + "_1234567", SERVER + "_123456789",
                 SERVER + "_DEADBEEF", SERVER + "_deadbeeg", MOUNT + "_12345678"):
        publish(tmp_path, name)
        assert not catalog.published()
        assert not catalog.rejected(unknown(name))
    publish(tmp_path, MOUNT)
    assert catalog.published()
    assert catalog.rejected(unknown(MOUNT))
    assert not catalog.rejected(unknown(MOUNT, "guessed"))
    assert not catalog.rejected(unknown(SIBLING))


@pytest.mark.parametrize("name", [SERVER, MOUNT])
@pytest.mark.parametrize("link", ["root", "directory", "schema"])
def test_symlinks_are_never_evidence(tmp_path, name, link):
    catalog = acp._McpCatalog(tmp_path, SERVER)
    target = publish(tmp_path / "elsewhere", name)
    schema = root(tmp_path) / name / target.name
    depth = {"root": 2, "directory": 1, "schema": 0}[link]
    for _ in range(depth):
        schema, target = schema.parent, target.parent
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.symlink_to(target)
    assert not catalog.published()
    assert not catalog.rejected(unknown(name))


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
async def test_mcp_startup_refreshes_only_drift_and_reuses_witness(tmp_path, monkeypatch, drift):
    monkeypatch.setattr("app.native_requests.profile_epoch", lambda home: "offline")
    owner = acp.AcpProfile(tmp_path)
    owner.mcp_ready_timeout = 0  # Both successful prompts must pass on the first scan.
    owner._prompt_start_interval = 0
    sid = "native-session"
    server = {"name": SERVER, "args": ["--require-active-acp-turn"], "env": []}
    setup = {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": [server]}
    prompt = {"sessionId": sid, "prompt": [{"type": "text", "text": "hello"}]}
    publish(tmp_path, SERVER)
    publish(tmp_path, SERVER + "_deadbeef")
    writes = []

    async def write(message, *, before_write, on_written, on_started):
        if before_write:
            await before_write()
        on_started()
        writes.append(message["method"])
        if message["method"] == "session/resume":
            mounted, = message["params"]["mcpServers"]
            if len(writes) == 1:
                assert mounted == server
                if drift:
                    publish(tmp_path, SERVER, tool="search_logs")
            elif not drift:
                assert mounted == server
                publish(tmp_path, MOUNT)
            else:
                refresh, = mounted["env"]
                assert refresh["name"] == "ORCHESTRA_ACP_REFRESH"
                assert re.fullmatch("[0-9a-f]{32}", refresh["value"])
                assert mounted["name"] == SERVER
                publish(tmp_path, MOUNT)
        if on_written:
            on_written()
        owner._pending[message["id"]].set_result({"sessionId": sid})

    owner._write = write
    await owner.request("session/resume", setup)
    owner.mux_config_hashes[sid] = b"prepared"
    if drift:
        previous = owner._mcp_catalogs[sid]
        assert previous.published()
        owner._note_prompt_activity(sid, "session/update", {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "id", "status": "failed",
            **unknown(SERVER, "search_logs"),
        }})
        assert previous.stale
    with pytest.raises(acp.AcpMcpNotReady, match="catalog unavailable"):
        await owner.request("session/prompt", prompt)
    assert owner._mcp_catalogs[sid].stale
    assert sid not in owner.mux_config_hashes
    assert writes == ["session/resume"]

    await owner.request("session/resume", setup)
    assert server["env"] == []
    await owner.request("session/prompt", prompt)
    catalog = owner._mcp_catalogs[sid]
    witness = catalog.witness
    assert witness[0] == root(tmp_path) / MOUNT / "send_message.json"
    await owner.request("session/prompt", prompt)
    assert catalog.witness is witness
    assert writes == ["session/resume", "session/resume", "session/prompt", "session/prompt"]
