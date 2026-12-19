"""Offline regression for a local ACP owner surviving an Orchestra restart."""

import asyncio
from collections import Counter
import os
import sys
from unittest.mock import AsyncMock

import pytest

from app import acp_mux, antigravity_acp as acp, backend_antigravity as agy, db
from app.acp_mux_client import AcpMuxClient, MCP_REVISION_FEATURE, MuxRefused
from app.mcp_proof import ACP_MCP_TOKEN_ENV, PROOF_ENV, check_mcp_proof
from app.session_state import DeliveryDeferred
from tests.test_acp_mux_v2_daemon_v1349 import connect, listener, short_path
from tests.test_antigravity_acp import end, owner_message, stand, turn, wait_prompt  # noqa: F401


@pytest.fixture
def source(tmp_path, monkeypatch):
    db.init_db()
    source = tmp_path / "mcp_stdio.py"
    source.write_text("version = 1\n")
    monkeypatch.setattr(acp, "_MCP_STDIO_PATH", source)
    return source


def change_source(source):
    stat = source.stat()
    source.write_text("version = 2\n")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert (source.stat().st_size, source.stat().st_mtime_ns) == (stat.st_size, stat.st_mtime_ns)


def native_methods(stand):
    return Counter(row["method"] for row in stand.trace())


def worker(stand, app_sid, *, home=None, resume=None, role="worker", mcp=True):
    backend = stand.backend(resume=resume, role=role)
    backend.app_session_id = app_sid
    backend.mcp_servers = {"orchestra": {
        "command": sys.executable,
        "args": ["-m", "app.mcp_stdio"] if home else [str(acp._MCP_STDIO_PATH)],
        "env": {
            "ORCHESTRA_ROLE": role,
            "ORCHESTRA_SCOPE": str(stand.home / role),
            "ORCHESTRA_SESSION_ID": app_sid,
        },
    }} if mcp else {}
    if home:
        backend.home = home
        backend._mux = AcpMuxClient(home)
    return backend


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", [None, "synthetic-account"])
async def test_direct_refresh_preserves_native_conversation(stand, source, monkeypatch, account_id):
    backend = worker(stand, "direct-app")
    if account_id:
        monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
        backend._account_id = account_id
        monkeypatch.setattr(backend, "_verify_turn_egress", AsyncMock())
        monkeypatch.setattr("app.provider_accounts.is_provider_account_disabled", lambda _: False)
        monkeypatch.setattr(acp.AcpProfile, "_prepare_account_spawn",
                            AsyncMock(return_value=agy.cli_environment(stand.home)))

    await backend.connect()
    assert backend._mux is None
    assert backend._owner.account_id == account_id
    events = await turn(backend, "first")
    assert end(events).metadata["ok"], [event.content for event in events if event.type == "error"]
    assert end(await turn(backend, "unchanged")).metadata["ok"]
    owner, sid = backend._owner, backend.session_id
    registration = owner.orchestra_mcp_registrations[sid]
    generation, config_hash = owner.transport_generation, owner.mux_config_hashes[sid]
    owner.mux_config_hashes["stale-cache-entry"] = b"old"
    assert native_methods(stand)["spawn"] == 1
    assert native_methods(stand)["session/resume"] == 0

    change_source(source)
    events = await turn(backend, "after edit")
    assert end(events).metadata["ok"], [event.content for event in events if event.type == "error"]
    assert backend.session_id == sid and owner.transport_generation != generation
    assert set(owner.mux_config_hashes) == {sid}
    assert owner.mux_config_hashes[sid] != config_hash
    assert owner.orchestra_mcp_registrations[sid] == registration
    methods = native_methods(stand)
    assert (methods["spawn"], methods["session/new"], methods["session/resume"]) == (2, 1, 1)
    roles = [row["role"] for row in stand.trace() if row["method"] == "prompt_start"]
    assert roles[0] == "[Orchestra role instructions]\nworker" and roles[1] == ""
    assert roles[2].startswith("Your Orchestra MCP server is ")


@pytest.mark.asyncio
async def test_mux_refresh_waits_for_active_run_and_rebinds_idle_sibling(stand, source, monkeypatch):
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
    monkeypatch.setattr(acp_mux, "_check_egress_for_policy", AsyncMock())
    stand.home.chmod(0o700)
    with short_path(stand.home.parent) as root:
        home = root / stand.home.name
        async with listener(home, "orchestra") as mux:
            async with connect(mux) as client:
                status = (await client.call("mux/hello", versions=[2], mcpRevision=True))["result"]
                assert MCP_REVISION_FEATURE in status["features"]
                assert status["mcpRevision"] == acp.orchestra_mcp_revision()
                assert native_methods(stand)["spawn"] == 0
            active = worker(stand, "active-app", home=home)
            idle = worker(stand, "idle-app", home=home, mcp=False)
            try:
                await active.send(owner_message("FG_LIVE_THOUGHT"))
                await asyncio.wait_for(active.wait_for_submission(), 3)
                await wait_prompt(stand)
                await idle._prepare_mux()
                old_lease = active._mux_lease.copy()
                native_sid, idle_sid = active.session_id, idle.session_id
                owner = acp.cached_profile(home)
                assert await active._mux.check_mcp_grant("active-app", old_lease["mcpGrantToken"])

                change_source(source)
                candidate = worker(stand, "new-app", home=home)
                try:
                    with pytest.raises(MuxRefused) as exc:
                        await candidate._prepare_mux()
                    assert (exc.value.code, exc.value.submission) == ("mcp_busy", "none")
                finally:
                    await candidate.disconnect()
                assert owner.transport_generation == old_lease["generation"]
                assert native_methods(stand)["spawn"] == 1
                assert await active._mux.check_mcp_grant("active-app", old_lease["mcpGrantToken"])
                assert native_methods(stand)["session/cancel"] == 0
                assert await active.detach()

                restarted = worker(stand, "active-app", home=home, resume=native_sid)
                try:
                    attached = await restarted.reattach({
                        "turn_ref": active._active_turn_ref,
                        "step_id": active._active_step_id,
                    })
                    assert attached["reattached"] is True
                    assert restarted._mux_lease["mcpRevision"] == old_lease["mcpRevision"]
                    with pytest.raises(DeliveryDeferred):
                        await restarted.send(owner_message("defer until fresh"))
                    assert native_methods(stand)["session/cancel"] == 0
                    assert await restarted.interrupt()
                    assert not await restarted._mux.check_mcp_grant("active-app", old_lease["mcpGrantToken"])

                    assert end(await turn(restarted, "continue after restart")).metadata["ok"]
                    assert restarted.session_id == native_sid
                    assert restarted._mux_lease["mcpGrantToken"] == old_lease["mcpGrantToken"]
                    assert restarted._mux_lease["mcpRevision"] == acp.orchestra_mcp_revision()
                    assert restarted._mux_lease["generation"] != old_lease["generation"]
                    assert end(await turn(idle, "idle sibling after refresh")).metadata["ok"]
                    assert idle.session_id == idle_sid
                    assert idle._mux_lease["generation"] == restarted._mux_lease["generation"]
                    assert end(await turn(restarted, "unchanged again")).metadata["ok"]
                    methods = native_methods(stand)
                    assert (methods["spawn"], methods["session/new"], methods["session/resume"]) == (2, 2, 2)
                    assert methods["session/cancel"] == 1
                    assert [row["text"] for row in stand.trace() if row["method"] == "prompt_start"] == [
                        "FG_LIVE_THOUGHT", "continue after restart", "idle sibling after refresh", "unchanged again",
                    ]
                    descriptors = [
                        row["params"]["mcpServers"][0] for row in stand.trace()
                        if row["method"] in {"session/new", "session/resume"} and row["params"]["mcpServers"]
                    ]
                    assert descriptors[0] == descriptors[1]
                    env = {item["name"]: item["value"] for item in descriptors[1]["env"]}
                    assert env["ORCHESTRA_ROLE"] == "worker"
                    assert env["ORCHESTRA_SCOPE"] == str(stand.home / "worker")
                    assert env[ACP_MCP_TOKEN_ENV] == old_lease["mcpGrantToken"]
                    assert check_mcp_proof("active-app", env[PROOF_ENV])
                    assert not check_mcp_proof("idle-app", env[PROOF_ENV])
                finally:
                    await restarted.disconnect()
            finally:
                await active.disconnect()
                await idle.disconnect()


@pytest.mark.asyncio
async def test_old_mux_stays_available_for_control_and_custom_mcp(stand, source, monkeypatch):
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
    monkeypatch.setattr(acp_mux, "_check_egress_for_policy", AsyncMock())
    send = acp_mux.Connection.send

    def legacy_send(conn, frame):
        result = frame.get("result")
        if isinstance(result, dict) and "features" in result:
            result["features"] = [feature for feature in result["features"] if feature != MCP_REVISION_FEATURE]
            if isinstance(result, dict):
                result.pop("mcpRevision", None)
        if frame.get("method") == "session/attached":
            frame["params"].pop("mcpRevision", None)
        send(conn, frame)

    monkeypatch.setattr(acp_mux.Connection, "send", legacy_send)
    stand.home.chmod(0o700)
    with short_path(stand.home.parent) as root:
        home = root / stand.home.name
        async with listener(home, "orchestra"):
            old = worker(stand, "old-app", home=home)
            new = worker(stand, "old-app", home=home)
            fresh = worker(stand, "fresh-app", home=home)
            custom = worker(stand, "custom-app", home=home, mcp=False)
            # The old app's client sent no revision and allowed the native turn.
            monkeypatch.setattr(old, "_local_mcp_revision", lambda: None)
            try:
                await old.send(owner_message("FG_LIVE_THOUGHT"))
                await asyncio.wait_for(old.wait_for_submission(), 3)
                await wait_prompt(stand)
                assert await old.detach()
                change_source(source)
                assert (await new.reattach({
                    "turn_ref": old._active_turn_ref, "step_id": old._active_step_id,
                }))["reattached"]
                with pytest.raises(DeliveryDeferred):
                    await new.send(owner_message("keep queued"))
                assert await new.interrupt()

                with pytest.raises(acp.AcpSessionError, match="Restart the local ACP mux"):
                    await new._prepare_mux()
                with pytest.raises(acp.AcpSessionError, match="Restart the local ACP mux"):
                    await fresh._prepare_mux()
                assert new.session_id == old.session_id
                assert native_methods(stand)["session/new"] == 1
                assert native_methods(stand)["session/resume"] == 0
                assert native_methods(stand)["session/prompt"] == 1

                custom.mcp_servers["custom"] = {"command": "/bin/false", "args": [], "env": {}}
                assert end(await turn(custom, "custom still works")).metadata["ok"]
                assert native_methods(stand)["spawn"] == 1
            finally:
                for backend in (old, new, fresh, custom):
                    await backend.disconnect()


@pytest.mark.asyncio
async def test_unchanged_reattach_can_steer_on_same_lease(stand, source, monkeypatch):
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
    monkeypatch.setattr(acp_mux, "_check_egress_for_policy", AsyncMock())
    stand.home.chmod(0o700)
    with short_path(stand.home.parent) as root:
        home = root / stand.home.name
        async with listener(home, "orchestra"):
            first = worker(stand, "same-app", home=home)
            resumed = worker(stand, "same-app", home=home)
            try:
                await first.send(owner_message("FG_LIVE_THOUGHT"))
                await asyncio.wait_for(first.wait_for_submission(), 3)
                await wait_prompt(stand)
                assert await first.detach()
                assert (await resumed.reattach({
                    "turn_ref": first._active_turn_ref, "step_id": first._active_step_id,
                }))["reattached"]
                await resumed.send(owner_message("steer after restart"))
                await asyncio.wait_for(resumed.wait_for_submission(), 3)
                assert end([event async for event in resumed.events()]).metadata["ok"]
                assert resumed.session_id == first.session_id
                methods = native_methods(stand)
                assert (methods["spawn"], methods["session/new"], methods["session/resume"]) == (1, 1, 0)
                assert (methods["session/prompt"], methods["session/cancel"]) == (2, 1)
            finally:
                await first.disconnect()
                await resumed.disconnect()


@pytest.mark.asyncio
async def test_mux_revision_mismatch_and_resume_refusal_leave_native_id_intact(stand, source, monkeypatch):
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
    monkeypatch.setattr(acp_mux, "_check_egress_for_policy", AsyncMock())
    stand.home.chmod(0o700)
    with short_path(stand.home.parent) as root:
        home = root / stand.home.name
        async with listener(home, "orchestra"):
            first = worker(stand, "resume-app", home=home)
            await first._prepare_mux()
            sid = first.session_id
            previous_revision = first._mux_lease["mcpRevision"]
            await first.disconnect()
            change_source(source)
            resumed = worker(stand, "resume-app", home=home, resume=sid)
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(acp_mux, "orchestra_mcp_revision", lambda: previous_revision)
                    with pytest.raises(MuxRefused, match="same Orchestra MCP revision") as exc:
                        await resumed._prepare_mux()
                    assert exc.value.submission == "none"
                assert native_methods(stand)["spawn"] == 1
                monkeypatch.setenv("AGY_MOCK_MODE", "resume-refusal")
                assert not end(await turn(resumed, "preserve native id")).metadata["ok"]
                assert resumed.session_id == sid
                methods = native_methods(stand)
                assert (methods["spawn"], methods["session/new"], methods["session/resume"]) == (2, 1, 1)
                assert methods["session/prompt"] == 0
            finally:
                await first.disconnect()
                await resumed.disconnect()
