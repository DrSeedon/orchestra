"""PR-2D offline tests: dedicated `agy-hub-mux.service` for Hub Gemini orchestrators.

Covers:
1. `ProfilePolicy` (`oauth` vs `hub_relay`): home scoping, Kesha v1 rejection,
   zero quota publishing/DB writes, fail-closed relay boundary without personal fallback.
2. 2 MiB `.ogg` `V-1407` native audio parity through `agy-hub-mux` (`32 MiB` frame limit,
   intact `audio/ogg` inline block, `promptCapabilities.audio` verification).
3. Chaos 4 (Kesha isolation): personal `oauth` mux serving a live Kesha v1 turn alongside
   a separate `hub-relay` mux subprocess; `SIGKILL` `hub-relay` mid-turn -> 0 errors and
   uninterrupted completion on the personal Kesha turn.
4. Hub Gemini orchestrator (`hub-gemini-4-neon`, `ORCHESTRA_HUB_ACP_MUX=1`) survives web
   restart via silent detach/reattach, `acp_mcp_turn_active` authorizes its MCP call via
   `mux_home_for_session`, and turn completes with 0 duplicate logs.
5. `ORCHESTRA_HUB_ACP_MUX=0` (default) leaves legacy direct-process Hub Gemini untouched.
6. Repo unit (`deploy/agy-hub-mux.service`) & cutover script (`scripts/cutover_hub_acp_mux.sh`)
   contract checks.

Runs 100% offline (`ORCHESTRA_ACP_OFFLINE=1`) with zero real network/Google calls.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import (
    acp_mux,
    acp_mux_client,
    acp_mux_policy,
    agy_acp_mux_daemon,
    antigravity_acp,
    backend_antigravity,
    db,
    native_requests,
    native_voice,
)
from app.acp_mux_client import AcpMuxClient, MuxRefused
from app.acp_mux_policy import (
    MUX_MODE_HUB_RELAY,
    MUX_MODE_OAUTH,
    hub_acp_mux_enabled,
    hub_relay_policy,
    mux_home_for_session,
    oauth_policy,
    parse_mux_mode,
    policy_from_env,
    use_external_mux_for_model,
)
from app.backend_antigravity import AntigravityBackend
from app.models import get_model_spec
from app.restart_drain import backend_survives
from app.routes import system as system_routes
from app.runtime_registry import BackendBuildContext
from tests.test_acp_mux_v2_daemon_v1349 import (
    MODEL,
    UPDATES,
    Vendor,
    connect,
    short_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HUB_NEON = "hub-gemini-4-neon"
HUB_HYDROGEN = "hub-gemini-4-hydrogen"
HUB_NEON_UNDERLYING = "gemini-4-neon-high"
HUB_HYDROGEN_UNDERLYING = "gemini-4-hydrogen-high"


class HubRelayVendor(Vendor):
    """Scripted offline ACP server supporting Hub Gemini models + `promptCapabilities.audio`."""

    def __init__(self, *, audio_capable: bool = True):
        super().__init__()
        self.audio_capable = audio_capable
        self.received_prompts: list[dict] = []

    async def start(self, owner):
        if owner.process is None:
            self.starts += 1
            owner.process = SimpleNamespace(returncode=None)
            owner.capabilities = {
                "sessionCapabilities": {"resume": {}, "close": {}},
                "promptCapabilities": {"audio": self.audio_capable},
            }

    async def request(self, owner, method, params, **kwargs):
        self.requests.append((method, params))
        sid = params.get("sessionId")
        if method in ("session/new", "session/resume"):
            return {
                "sessionId": sid or f"hub-sid-{len(self.requests)}",
                "models": {
                    "currentModelId": HUB_NEON_UNDERLYING,
                    "availableModels": [
                        {"modelId": HUB_NEON_UNDERLYING},
                        {"modelId": HUB_HYDROGEN_UNDERLYING},
                        {"modelId": MODEL},
                    ],
                },
            }
        if method == "session/prompt":
            self.received_prompts.append(params)
            await kwargs["before_write"]()
            terminal = asyncio.get_running_loop().create_future()
            self.pending[sid] = terminal
            kwargs["on_written"]()
            for update in UPDATES:
                owner.listeners[sid](update)
            try:
                return await terminal
            finally:
                self.pending.pop(sid, None)
        return {}


@asynccontextmanager
async def _loopback_proxy():
    """Start an ephemeral loopback TCP listener acting as the relay HTTPS proxy."""
    async def _noop(reader, writer):
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    server = await asyncio.start_server(_noop, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        await server.wait_closed()


def _init_isolated_db(tmp_path: Path, monkeypatch) -> Path:
    db_path = tmp_path / "orchestra.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    native_requests._schema_initialized.clear()
    acp_mux._epoch_cache.clear()
    db.init_db(db_path)
    return db_path


def _orch_mcp_servers(app_sid: str) -> dict:
    return {
        "orchestra": {
            "command": sys.executable,
            "args": ["-m", "app.mcp_stdio"],
            "env": {"ORCHESTRA_SESSION_ID": app_sid},
        }
    }


def _make_hub_backend(
    cwd: Path,
    *,
    app_sid: str,
    model: str = HUB_NEON,
    home_override: Path | None = None,
) -> AntigravityBackend:
    spec = get_model_spec(model)
    ctx = BackendBuildContext(
        model=model,
        provider="antigravity",
        cwd=str(cwd),
        system_prompt="",
        mcp_servers=_orch_mcp_servers(app_sid),
        resume_session_id=None,
        is_orchestrator=True,
        scope=str(cwd),
        pipeline="default",
        role="orchestrator",
        profile="personal",
        effort="high",
        context_limit=spec.context_length,
    )
    backend = AntigravityBackend(ctx)
    if home_override is not None:
        backend.home = home_override
    backend.app_session_id = app_sid
    return backend


def _patch_offline_vendor(monkeypatch, fake: Vendor) -> None:
    owner_class = antigravity_acp.AcpProfile
    monkeypatch.setattr(owner_class, "_check_settings", lambda self: None)
    monkeypatch.setattr(owner_class, "start", lambda self: fake.start(self))
    monkeypatch.setattr(owner_class, "request", lambda self, *a, **k: fake.request(self, *a, **k))
    monkeypatch.setattr(owner_class, "notify", lambda self, *a: fake.notify(self, *a))

    async def _close(owner, reason):
        owner.failure = reason
        owner.process = None
        tasks = list(owner.mux_idle_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    monkeypatch.setattr(owner_class, "close", _close)


# ── 1. ProfilePolicy, Routing & Enforcement ──────────────────────────────────


def test_profile_policy_oauth_vs_hub_relay_and_home_scoping(tmp_path, monkeypatch):
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)
    other_home = tmp_path / "other"
    other_home.mkdir(mode=0o700)

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))

    # Mode parsing
    assert parse_mux_mode("oauth") == MUX_MODE_OAUTH
    assert parse_mux_mode("hub-relay") == MUX_MODE_HUB_RELAY
    assert parse_mux_mode("hub_relay") == MUX_MODE_HUB_RELAY
    with pytest.raises(ValueError):
        parse_mux_mode("invalid-mode")

    # OAuth policy defaults
    op = oauth_policy([oauth_home])
    assert op.mode == MUX_MODE_OAUTH
    assert op.allow_kesha is True
    assert op.publish_quota is True
    assert op.enforce_oauth_egress is True
    assert op.enforce_oauth_quota is True
    assert op.provider_name == "antigravity"
    assert op.allows_peer_role("kesha") is True
    assert op.allows_peer_role("orchestra") is True
    assert op.allows_peer_role(None) is False
    assert op.validate_home(oauth_home) == oauth_home.resolve()

    # Hub-relay policy defaults
    hp = hub_relay_policy([relay_home])
    assert hp.mode == MUX_MODE_HUB_RELAY
    assert hp.allow_kesha is False
    assert hp.publish_quota is False
    assert hp.enforce_oauth_egress is False
    assert hp.enforce_oauth_quota is False
    assert hp.provider_name == "hub"
    assert hp.allows_peer_role("kesha") is False
    assert hp.allows_peer_role("orchestra") is True
    assert hp.state_db_path == (relay_home / ".acp-mux-state.db").resolve()
    assert hp.safety_file_path == (relay_home / ".acp-mux-safety.json").resolve()
    assert hp.validate_home(relay_home) == relay_home.resolve()

    # Hub-relay policy strictly rejects personal OAuth home and non-relay homes
    with pytest.raises(ValueError, match="personal OAuth"):
        hub_relay_policy([oauth_home])
    with pytest.raises(ValueError, match="does not match configured relay_home"):
        hub_relay_policy([other_home])
    with pytest.raises(ValueError, match="not in allowed_homes"):
        hp.validate_home(other_home)
    with pytest.raises(ValueError):
        acp_mux.AcpMux(other_home, standalone=True, policy=hp)

    # Env construction
    monkeypatch.setenv("AGY_ACP_MUX_MODE", "hub-relay")
    monkeypatch.setenv("AGY_ACP_MUX_HOMES", str(relay_home))
    env_policy = policy_from_env()
    assert env_policy.is_hub_relay
    assert env_policy.allowed_homes == (relay_home.resolve(),)

    monkeypatch.setenv("AGY_ACP_MUX_HOMES", str(other_home))
    with pytest.raises(ValueError):
        policy_from_env()


def test_mux_home_for_session_and_feature_flag(tmp_path, monkeypatch):
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())

    # Default ORCHESTRA_HUB_ACP_MUX is disabled ("0")
    monkeypatch.delenv("ORCHESTRA_HUB_ACP_MUX", raising=False)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    assert hub_acp_mux_enabled() is False
    assert use_external_mux_for_model(HUB_NEON) is False
    assert use_external_mux_for_model(f"antigravity/{MODEL}") is True

    # Flag enabled independently of personal ORCHESTRA_EXTERNAL_ACP_MUX
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
    assert hub_acp_mux_enabled() is True
    assert use_external_mux_for_model(HUB_NEON) is True
    assert use_external_mux_for_model(HUB_HYDROGEN) is True
    assert use_external_mux_for_model(f"antigravity/{MODEL}") is False

    # Single source of truth for both dict rows and object sessions
    for target in (
        {"model": HUB_NEON, "profile": "personal"},
        {"model": HUB_HYDROGEN, "profile": "personal"},
        SimpleNamespace(model=HUB_NEON, profile="personal"),
        SimpleNamespace(model=HUB_HYDROGEN, profile="personal"),
    ):
        assert mux_home_for_session(target) == relay_home.resolve()

    for target in (
        {"model": f"antigravity/{MODEL}", "profile": "personal"},
        SimpleNamespace(model=f"antigravity/{MODEL}", profile="personal"),
    ):
        assert mux_home_for_session(target) == oauth_home.resolve()


@pytest.mark.asyncio
async def test_hub_relay_policy_rejects_kesha_and_skips_quota_and_fails_closed(tmp_path, monkeypatch):
    _init_isolated_db(tmp_path, monkeypatch)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))

    # Fail loudly if hub-relay ever touches OAuth egress, OAuth quota, or activity DB writes.
    def _forbid(*args, **kwargs):
        raise AssertionError("hub-relay mux must NEVER touch personal OAuth egress/quota/activity")

    monkeypatch.setattr(acp_mux, "_egress", AsyncMock(side_effect=_forbid))
    monkeypatch.setattr(acp_mux, "_native_boundary", _forbid)
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock(side_effect=_forbid))
    monkeypatch.setattr(acp_mux, "_refresh_standalone_quota", AsyncMock(side_effect=_forbid))
    monkeypatch.setattr(acp_mux, "_store_standalone_quota", _forbid)
    monkeypatch.setattr(acp_mux, "record_provider_activity", _forbid)
    monkeypatch.setattr(backend_antigravity, "_publish_quota", _forbid)
    # Even if personal OAuth antigravity is disabled, hub-relay stays operational (checks "hub").
    monkeypatch.setattr("app.models.is_provider_disabled", lambda name: name == "antigravity")

    fake = HubRelayVendor(audio_capable=True)
    _patch_offline_vendor(monkeypatch, fake)

    try:
        async with _loopback_proxy() as proxy_port:
            monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", str(proxy_port))
            policy = hub_relay_policy([relay_home])

            with short_path(relay_home.parent) as sp:
                sock_home = sp / relay_home.name
                roles = iter(("kesha", "orchestra", "orchestra"))
                mux = acp_mux.AcpMux(
                    sock_home,
                    peer_auth=lambda *_: next(roles),
                    standalone=True,
                    policy=policy,
                )
                await mux.start()
                try:
                    # 1. Kesha v1 peer is cleanly rejected before any frame is served.
                    async with connect(mux) as kesha_conn:
                        await kesha_conn.write({
                            "id": 1,
                            "method": "session/open",
                            "params": {"token": "a" * 64, "origin": "telegram", "cwd": str(relay_home)},
                        })
                        eof = await asyncio.wait_for(kesha_conn.reader.readline(), 2)
                        assert eof == b""

                    # 2. Orchestra v2.1 client connects, hello reports mode=hub_relay, quotaSnapshot writes nothing.
                    client = AcpMuxClient(sock_home)
                    await client.connect(detach_grace_s=120.0, client_generation="web-hub-1")
                    try:
                        snap = await client.quota_snapshot(refresh=True, force=True)
                        assert snap["publish_quota"] is False
                        assert snap["mode"] == MUX_MODE_HUB_RELAY
                        assert snap["data"] == {}
                        assert snap["five_hour"] == {}
                        assert snap["cooldown"] is None

                        lease = await client.prepare_session(
                            app_session_id="hub-policy-test",
                            cwd=relay_home,
                            model=HUB_NEON_UNDERLYING,
                            effort="high",
                            mcp_servers=[{"name": "orchestra", **_orch_mcp_servers("hub-policy-test")["orchestra"]}],
                        )
                        sid = lease["sessionId"]
                        owner = acp_mux.cached_profile(sock_home)
                        assert owner is not None
                        assert owner.relay_spec is not None

                        # Quota update during turn must NOT call _store_standalone_quota / _publish_quota.
                        submitted = asyncio.Event()

                        async def _run_turn():
                            async for _ in client.prompt_turn(
                                session_id=sid,
                                logical_turn_id="l1",
                                step_id="l1:0",
                                blocks=[{"type": "text", "text": "ping"}],
                                model=HUB_NEON_UNDERLYING,
                                effort="high",
                                on_submitted=submitted.set,
                                include_seq=True,
                            ):
                                pass

                        t = asyncio.create_task(_run_turn())
                        await asyncio.wait_for(submitted.wait(), 3)
                        owner.listeners[sid]({
                            "sessionUpdate": "usage_update",
                            "used": 100,
                            "quota": {"gemini-weekly": 0.1, "gemini-5h": 0.1},
                        })
                        fake.finish(sid)
                        await asyncio.wait_for(t, 3)
                    finally:
                        await client.disconnect()
                finally:
                    await mux.close()

        # 3. Relay proxy closed -> fail-closed without personal OAuth fallback & safety file recorded.
        await antigravity_acp.shutdown_profiles()
        closed_policy = hub_relay_policy([relay_home])  # proxy_port is now closed!
        with short_path(relay_home.parent) as sp:
            sock_home = sp / relay_home.name
            mux = acp_mux.AcpMux(
                sock_home,
                peer_auth=lambda *_: "orchestra",
                standalone=True,
                policy=closed_policy,
            )
            await mux.start()
            try:
                client = AcpMuxClient(sock_home)
                await client.connect(detach_grace_s=120.0)
                try:
                    with pytest.raises(MuxRefused):
                        await client.prepare_session(
                            app_session_id="hub-down",
                            cwd=relay_home,
                            model=HUB_NEON_UNDERLYING,
                            effort="high",
                        )
                    assert closed_policy.safety_file_path.is_file()
                    safety = json.loads(closed_policy.safety_file_path.read_text())
                    assert safety["mode"] == MUX_MODE_HUB_RELAY
                    assert safety["event"] == "relay_proxy_unreachable"
                finally:
                    await client.disconnect()
            finally:
                await mux.close()
    finally:
        await antigravity_acp.shutdown_profiles()


def test_daemon_private_state_db_and_zero_http_imports(tmp_path, monkeypatch):
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))
    monkeypatch.delenv("AGY_ACP_MUX_HOMES", raising=False)
    monkeypatch.setenv("AGY_ACP_MUX_MODE", "hub-relay")

    homes = agy_acp_mux_daemon._profile_homes()
    assert homes == (relay_home.resolve(),)

    policy = policy_from_env(mode="hub-relay", homes=homes)
    orig_db_path = db.DB_PATH
    try:
        agy_acp_mux_daemon._configure_private_state_db(policy)
        assert db.DB_PATH == policy.state_db_path
        assert os.environ["ORCHESTRA_DB_PATH"] == str(policy.state_db_path)
    finally:
        db.DB_PATH = orig_db_path

    # Verify app/acp_mux_policy.py never pulls in FastAPI / Starlette / Uvicorn.
    code = (
        "import importlib.abc, sys\n"
        "class BlockHTTP(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in {'fastapi', 'starlette', 'uvicorn'}:\n"
        "            raise AssertionError(f'Forbidden HTTP import: {name}')\n"
        "sys.meta_path.insert(0, BlockHTTP())\n"
        "import app.acp_mux_policy, app.agy_acp_mux_daemon\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


# ── 2. 2 MiB .ogg V-1407 Native Audio Parity Through agy-hub-mux ─────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("hub_model", [HUB_NEON, HUB_HYDROGEN])
async def test_hub_gemini_2mib_ogg_native_audio_parity_through_mux(tmp_path, monkeypatch, hub_model):
    """2 MiB .ogg inline audio traverses agy-hub-mux (32 MiB MAX_FRAME) intact with promptCapabilities.audio."""
    assert acp_mux.MAX_FRAME == 32 * 1024 * 1024
    assert acp_mux_client.MAX_FRAME == 32 * 1024 * 1024

    _init_isolated_db(tmp_path, monkeypatch)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)
    work = tmp_path / "work"
    work.mkdir()

    # Create a real 2 MiB Ogg payload (~2.67 MiB base64 JSON frame -> exceeds 1 MiB non-audio limit!).
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir()
    ogg_bytes = b"OggS" + (b"\x01\x02\x03\x04" * (512 * 1024 - 1))
    assert len(ogg_bytes) == 2 * 1024 * 1024
    ogg_path = uploads_dir / "voice-2mib.ogg"
    ogg_path.write_bytes(ogg_bytes)

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)

    # Redirect inline audio upload root lookup inside backend_antigravity to tmp_path/uploads.
    orig_build = native_voice.build_inline_audio_blocks
    monkeypatch.setattr(
        native_voice,
        "build_inline_audio_blocks",
        lambda text, _uploads_dir: orig_build(text, uploads_dir),
    )

    fake = HubRelayVendor(audio_capable=True)
    _patch_offline_vendor(monkeypatch, fake)

    try:
        async with _loopback_proxy() as proxy_port:
            monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", str(proxy_port))
            policy = hub_relay_policy([relay_home])

            with short_path(relay_home.parent) as sp:
                sock_home = sp / relay_home.name
                mux = acp_mux.AcpMux(
                    sock_home,
                    peer_auth=lambda *_: "orchestra",
                    standalone=True,
                    policy=policy,
                )
                await mux.start()
                try:
                    backend = _make_hub_backend(
                        work,
                        app_sid=f"audio-{hub_model}",
                        model=hub_model,
                        home_override=sock_home,
                    )
                    await backend.connect()
                    assert backend._mux is not None
                    assert backend._owner is None

                    voice_tag = native_voice.format_native_voice_tag(ogg_path, 45, source="voice")
                    await backend.send(f"{voice_tag}\nSummarize this voice note.")

                    # Wait until fake vendor receives session/prompt with the 2 MiB audio block.
                    for _ in range(100):
                        if fake.pending:
                            break
                        await asyncio.sleep(0.02)
                    assert fake.pending, "session/prompt did not reach vendor"
                    sid = next(iter(fake.pending))
                    fake.finish(sid)

                    events = [ev async for ev in backend.events()]
                    turn_end = [ev for ev in events if ev.type == "turn_end"]
                    assert len(turn_end) == 1
                    assert turn_end[0].metadata["ok"] is True

                    assert len(fake.received_prompts) == 1
                    prompt_blocks = fake.received_prompts[0]["prompt"]
                    audio_blocks = [b for b in prompt_blocks if b.get("type") == "audio"]
                    assert len(audio_blocks) == 1
                    assert audio_blocks[0]["mimeType"] == "audio/ogg"
                    decoded = base64.b64decode(audio_blocks[0]["data"], validate=True)
                    assert decoded == ogg_bytes
                    assert backend._mux_lease["capabilities"]["promptCapabilities"]["audio"] is True
                finally:
                    await backend.disconnect()
                    await mux.close()
    finally:
        await antigravity_acp.shutdown_profiles()


@pytest.mark.asyncio
async def test_hub_gemini_readiness_and_audio_capability_gating(tmp_path, monkeypatch):
    """antigravity_readiness fails closed when agy-hub-mux is down; audio blocked when capability=False."""
    _init_isolated_db(tmp_path, monkeypatch)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)
    (relay_root / "bin").mkdir(parents=True)
    fake_bin = relay_root / "bin" / "agy-wrapper"
    fake_bin.write_text("#!/bin/sh\n")
    work = tmp_path / "work"
    work.mkdir()

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)

    ctx = SimpleNamespace(model=HUB_NEON, profile="personal")
    # 1. Mux down -> readiness fails closed!
    down_res = await backend_antigravity.antigravity_readiness(ctx)
    assert down_res.catalog_ready is False
    assert "unavailable" in down_res.reason.lower()

    # 2. Mux up with audio_capable=False -> readiness OK, direct audio block rejected by mux!
    fake = HubRelayVendor(audio_capable=False)
    _patch_offline_vendor(monkeypatch, fake)
    try:
        async with _loopback_proxy() as proxy_port:
            monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", str(proxy_port))
            policy = hub_relay_policy([relay_home])
            with short_path(relay_home.parent) as sp:
                sock_home = sp / relay_home.name
                monkeypatch.setattr(acp_mux_policy, "relay_home_path", lambda **_: sock_home)
                mux = acp_mux.AcpMux(
                    sock_home,
                    peer_auth=lambda *_: "orchestra",
                    standalone=True,
                    policy=policy,
                )
                await mux.start()
                try:
                    up_res = await backend_antigravity.antigravity_readiness(ctx)
                    assert up_res.credentials_ready is True
                    assert up_res.catalog_ready is True

                    client = AcpMuxClient(sock_home)
                    await client.connect(detach_grace_s=120.0)
                    try:
                        lease = await client.prepare_session(
                            app_session_id="no-audio-hub",
                            cwd=relay_home,
                            model=HUB_NEON_UNDERLYING,
                            effort="high",
                        )
                        assert lease["capabilities"]["promptCapabilities"]["audio"] is False
                        ogg_b64 = base64.b64encode(b"OggS-small").decode("ascii")
                        with pytest.raises(MuxRefused):
                            async for _ in client.prompt_turn(
                                session_id=lease["sessionId"],
                                logical_turn_id="na-1",
                                step_id="na-1:0",
                                blocks=[
                                    {"type": "text", "text": "listen"},
                                    {"type": "audio", "mimeType": "audio/ogg", "data": ogg_b64},
                                ],
                                model=HUB_NEON_UNDERLYING,
                                effort="high",
                                include_seq=True,
                            ):
                                pass
                    finally:
                        await client.disconnect()
                finally:
                    await mux.close()
    finally:
        await antigravity_acp.shutdown_profiles()


# ── 3. Chaos 4: Kesha Survives Hard SIGKILL of Dedicated agy-hub-mux ─────────


HUB_MUX_SUBPROCESS_SCRIPT = """
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from app import acp_mux, antigravity_acp, db, native_requests
from app.acp_mux_policy import hub_relay_policy

relay_home = Path(sys.argv[1])
proxy_port = int(sys.argv[2])
state_db = Path(sys.argv[3])
os.environ["T3_VPS_AGY_PROXY_PORT"] = str(proxy_port)
os.environ["ORCHESTRA_DB_PATH"] = str(state_db)
db.DB_PATH = state_db
native_requests._schema_initialized.clear()
db.init_db(state_db)


class FakeHubVendor:
    def __init__(self):
        self.pending = {}

    async def start(self, owner):
        if owner.process is None:
            owner.process = SimpleNamespace(returncode=None)
            owner.capabilities = {
                "sessionCapabilities": {"resume": {}, "close": {}},
                "promptCapabilities": {"audio": True},
            }

    async def request(self, owner, method, params, **kwargs):
        sid = params.get("sessionId")
        if method in ("session/new", "session/resume"):
            return {
                "sessionId": sid or "hub-child-sid",
                "models": {
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [{"modelId": "gemini-4-neon-high"}],
                },
            }
        if method == "session/prompt":
            await kwargs["before_write"]()
            fut = asyncio.get_running_loop().create_future()
            self.pending[sid] = fut
            kwargs["on_written"]()
            owner.listeners[sid]({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "hub-in-flight"},
            })
            return await fut
        return {}

    async def notify(self, owner, method, params):
        pass


async def main():
    fake = FakeHubVendor()
    antigravity_acp.AcpProfile._check_settings = lambda self: None
    antigravity_acp.AcpProfile.start = lambda self: fake.start(self)
    antigravity_acp.AcpProfile.request = lambda self, *a, **k: fake.request(self, *a, **k)
    antigravity_acp.AcpProfile.notify = lambda self, *a: fake.notify(self, *a)
    policy = hub_relay_policy([relay_home])
    mux = acp_mux.AcpMux(
        relay_home,
        peer_auth=lambda *_: "orchestra",
        standalone=True,
        policy=policy,
    )
    await mux.start()
    print(json.dumps({"ready": True, "sock": str(mux.path), "pid": os.getpid()}), flush=True)
    await asyncio.Future()


asyncio.run(main())
"""


@pytest.mark.asyncio
async def test_chaos4_kesha_survives_hub_relay_mux_sigkill(tmp_path, monkeypatch):
    """Chaos 4: SIGKILL dedicated hub-relay mux mid-turn -> 0 errors on live personal Kesha v1 turn."""
    _init_isolated_db(tmp_path, monkeypatch)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))
    monkeypatch.setattr(acp_mux, "_egress", AsyncMock())
    monkeypatch.setattr(acp_mux, "_native_boundary", lambda: None)
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
    monkeypatch.setattr(acp_mux, "record_provider_activity", lambda _: None)
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)

    fake_oauth = Vendor()
    _patch_offline_vendor(monkeypatch, fake_oauth)

    hub_proc = None
    try:
        async with _loopback_proxy() as proxy_port:
            # Start personal OAuth mux serving a live Kesha v1 turn.
            with short_path(oauth_home.parent) as sp_oauth, short_path(relay_home.parent) as sp_relay:
                oauth_sock_home = sp_oauth / oauth_home.name
                relay_sock_home = sp_relay / relay_home.name
                oauth_mux = acp_mux.AcpMux(
                    oauth_sock_home,
                    peer_auth=lambda *_: "kesha",
                    standalone=True,
                    policy=oauth_policy([oauth_home]),
                )
                await oauth_mux.start()
                oauth_inode = oauth_mux.path.stat().st_ino
                try:
                    # Launch isolated hub-relay mux in its own OS process (separate cgroup/process boundary).
                    child_env = {
                        **os.environ,
                        "T3_VPS_ROOT": str(relay_root),
                        "ORCHESTRA_HUB_DIRECT_PROVIDERS": "antigravity",
                        "PYTHONPATH": str(REPO_ROOT),
                    }
                    hub_state_db = relay_home / ".acp-mux-state.db"
                    hub_proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        HUB_MUX_SUBPROCESS_SCRIPT,
                        str(relay_sock_home),
                        str(proxy_port),
                        str(hub_state_db),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=child_env,
                        # The socket path uses /proc/self/fd in both processes.
                        pass_fds=(int(sp_relay.name),),
                    )
                    ready_line = await asyncio.wait_for(hub_proc.stdout.readline(), 10)
                    if not ready_line:
                        _, err = await asyncio.wait_for(hub_proc.communicate(), 3)
                        pytest.fail(f"hub-relay mux child failed to start: {err.decode()}")
                    ready_info = json.loads(ready_line)
                    assert ready_info["ready"] is True

                    # 1. Start live Kesha v1 turn on personal OAuth mux.
                    async with connect(oauth_mux) as kesha:
                        await kesha.call("session/open", token="a" * 64, origin="telegram", cwd=str(oauth_home))
                        kesha_rpc = await kesha.send(
                            "session/prompt",
                            sessionId=None,
                            origin="telegram",
                            model=MODEL,
                            turnId="b" * 32,
                            blocks=[{"type": "text", "text": "kesha live turn"}],
                        )
                        attached = await kesha.read()
                        assert attached["method"] == "session/attached"
                        kesha_sid = attached["params"]["sessionId"]
                        assert await kesha.read() == {"method": "session/submitted", "params": {"sessionId": kesha_sid}}
                        for upd in UPDATES[1:]:
                            assert await kesha.read() == {
                                "method": "session/update",
                                "params": {"sessionId": kesha_sid, "update": upd},
                            }
                        oauth_owner = acp_mux.cached_profile(oauth_sock_home)
                        oauth_vendor_proc = oauth_owner.process
                        oauth_vendor_gen = oauth_owner.transport_generation

                        # 2. Start live Hub Gemini v2.1 turn on the separate hub-relay mux process.
                        hub_client = AcpMuxClient(relay_sock_home)
                        await hub_client.connect(detach_grace_s=120.0)
                        hub_lease = await hub_client.prepare_session(
                            app_session_id="hub-chaos4",
                            cwd=relay_home,
                            model=HUB_NEON_UNDERLYING,
                            effort="high",
                        )
                        hub_submitted = asyncio.Event()
                        hub_chunk_seen = asyncio.Event()

                        async def _consume_hub():
                            async for ev in hub_client.prompt_turn(
                                session_id=hub_lease["sessionId"],
                                logical_turn_id="hub-l1",
                                step_id="hub-l1:0",
                                blocks=[{"type": "text", "text": "hub live turn"}],
                                model=HUB_NEON_UNDERLYING,
                                effort="high",
                                on_submitted=hub_submitted.set,
                                include_seq=True,
                            ):
                                if getattr(ev, "update", None):
                                    hub_chunk_seen.set()

                        hub_task = asyncio.create_task(_consume_hub())
                        await asyncio.wait_for(hub_submitted.wait(), 5)
                        await asyncio.wait_for(hub_chunk_seen.wait(), 5)

                        # 3. Hard SIGKILL the hub-relay mux mid-turn!
                        hub_proc.kill()
                        rc = await asyncio.wait_for(hub_proc.wait(), 5)
                        assert rc == -signal.SIGKILL

                        # Hub turn fails with connection loss, NEVER affecting personal OAuth mux.
                        with pytest.raises(Exception):
                            await asyncio.wait_for(hub_task, 5)
                        await hub_client.disconnect()

                        # 4. Personal Kesha turn continues uninterrupted with 0 errors!
                        assert oauth_mux.path.stat().st_ino == oauth_inode
                        assert oauth_owner.process is oauth_vendor_proc
                        assert oauth_owner.transport_generation == oauth_vendor_gen
                        assert kesha_sid in fake_oauth.pending
                        for text in ("kesha-after-hub-kill-1", "kesha-after-hub-kill-2"):
                            upd = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
                            oauth_owner.listeners[kesha_sid](upd)
                            assert await kesha.read() == {
                                "method": "session/update",
                                "params": {"sessionId": kesha_sid, "update": upd},
                            }
                        fake_oauth.finish(kesha_sid)
                        final = await kesha.read()
                        assert final["id"] == kesha_rpc
                        assert final["result"]["stopReason"] == "end_turn"
                finally:
                    await oauth_mux.close()
    finally:
        if hub_proc is not None and hub_proc.returncode is None:
            hub_proc.kill()
            await hub_proc.wait()
        await antigravity_acp.shutdown_profiles()


# ── 4. Hub Gemini Orchestrator Survives Web Restart + acp_mcp_turn_active ────


@pytest.fixture
def restart_relay_root():
    # Reattach resolves the persisted HOME before connecting to its Unix socket.
    with TemporaryDirectory(prefix="orch-acp-", dir="/tmp") as directory:
        yield Path(directory).resolve()


@pytest.mark.asyncio
async def test_hub_gemini_orchestrator_survives_web_restart_and_mcp_grant(
    tmp_path, monkeypatch, restart_relay_root,
):
    """Hub Gemini (ORCHESTRA_HUB_ACP_MUX=1) detaches on web restart, authorizes MCP via
    `mux_home_for_session`, reattaches via `agy-hub-mux` v2.1, and finishes with 0 dup logs."""
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = restart_relay_root
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)
    work = tmp_path / "work"
    work.mkdir()

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", str(oauth_home.resolve()))
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)

    app_sid = "orch-hub-neon-1"
    db.save_session({
        "id": app_sid,
        "name": "HubNeon-orchestrator",
        "role": "orchestrator",
        "scope": str(work),
        "cwd": str(work),
        "model": HUB_NEON,
        "system_prompt": "",
        "backend_type": "antigravity",
        "status": "running",
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": "",
        "is_orchestrator": True,
        "color": "",
        "profile": "personal",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    })

    fake = HubRelayVendor(audio_capable=True)
    _patch_offline_vendor(monkeypatch, fake)

    try:
        async with _loopback_proxy() as proxy_port:
            monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", str(proxy_port))
            policy = hub_relay_policy([relay_home])

            with short_path(relay_home.parent) as sp:
                sock_home = sp / relay_home.name
                mux = acp_mux.AcpMux(
                    sock_home,
                    peer_auth=lambda *_: "orchestra",
                    standalone=True,
                    policy=policy,
                )
                await mux.start()
                try:
                    # 1. Generation 1 web starts a Hub Gemini orchestrator turn.
                    backend1 = _make_hub_backend(work, app_sid=app_sid, model=HUB_NEON)
                    assert backend1.home == relay_home
                    await backend1.connect()
                    assert backend1._mux is not None

                    await backend1.send("Execute zero-downtime task")
                    for _ in range(100):
                        if fake.pending and backend1._active_step_id:
                            break
                        await asyncio.sleep(0.02)
                    assert fake.pending
                    native_sid = next(iter(fake.pending))
                    owner = acp_mux.cached_profile(sock_home)
                    grant_token = backend1._mux_lease["mcpGrantToken"]

                    # Verify survives_restart & DrainController backend_survives are True!
                    assert backend1.survives_restart(target="web") is True
                    fake_session = SimpleNamespace(_backend=backend1, _compacting=False, backend_type="antigravity")
                    assert backend_survives(fake_session, target="web") is True

                    # Commit a couple of initial chunks before web restart.
                    owner.listeners[native_sid]({
                        "sessionUpdate": "tool_call",
                        "toolCallId": "t-pre",
                        "title": "Pre-restart tool",
                    })
                    for _ in range(50):
                        if backend1._last_durable_seq >= 4:
                            break
                        await asyncio.sleep(0.02)

                    # 2. Simulate web restart: detach without cancelling StepRun!
                    assert await backend1.detach() is True
                    assert fake.cancelled.empty()

                    # Verify runtime_attachments persisted in SQLite.
                    attachments = db.runtime_attachment_list_active(runtime_kind="acp_mux")
                    assert len(attachments) == 1
                    att = attachments[0]
                    assert att["session_id"] == app_sid
                    assert Path(json.loads(att["payload_json"])["mux_home"]) == relay_home

                    # 3. During detached window, MCP tool calls `acp_mcp_turn_active`!
                    #    MUST route via `mux_home_for_session` to `agy-hub-mux` and authorize cleanly!
                    assert await system_routes.acp_mcp_turn_active(app_sid, grant_token, proof_verified=True) is True
                    assert await system_routes.acp_mcp_turn_active(app_sid, "wrong-token", proof_verified=True) is False

                    # Emit events while web is completely offline (detached).
                    owner.listeners[native_sid]({
                        "sessionUpdate": "tool_call",
                        "toolCallId": "t-during",
                        "title": "During-restart tool",
                    })
                    owner.listeners[native_sid]({
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": " survived-hub-restart"},
                    })

                    # 4. Generation 2 web boots and reattaches cleanly to `agy-hub-mux`.
                    backend2 = _make_hub_backend(work, app_sid=app_sid, model=HUB_NEON)
                    res = await backend2.reattach(att)
                    assert res["reattached"] is True, res
                    assert res["native_session_id"] == native_sid
                    assert backend2._mux_lease["capabilities"]["promptCapabilities"]["audio"] is True

                    # MCP grant stays authorized while reattached.
                    assert await system_routes.acp_mcp_turn_active(app_sid, grant_token, proof_verified=True) is True

                    # Emit final chunk and finish turn.
                    owner.listeners[native_sid]({
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": " done!"},
                    })
                    fake.finish(native_sid)

                    events2 = [ev async for ev in backend2.events()]
                    turn_ends = [ev for ev in events2 if ev.type == "turn_end"]
                    assert len(turn_ends) == 1
                    assert turn_ends[0].metadata["ok"] is True
                    assert "survived-hub-restart" in turn_ends[0].metadata["assistant_text"]
                    assert "done!" in turn_ends[0].metadata["assistant_text"]

                    # Verify 0 duplicate runtime logs & attachment cleared & grant revoked after terminal.
                    with db._conn(db_path) as conn:
                        rt_rows = conn.execute(
                            "SELECT event_id, COUNT(*) AS cnt FROM logs WHERE session_id=? AND event_id LIKE 'rt:%' GROUP BY event_id",
                            (app_sid,),
                        ).fetchall()
                    assert rt_rows, "Expected durable rt:* log rows committed"
                    assert all(row["cnt"] == 1 for row in rt_rows), f"Duplicate rt:* logs: {rt_rows}"
                    assert db.runtime_attachment_list_active(runtime_kind="acp_mux") == []
                    assert await system_routes.acp_mcp_turn_active(app_sid, grant_token, proof_verified=True) is False
                    await backend2.disconnect()
                finally:
                    await mux.close()
    finally:
        await antigravity_acp.shutdown_profiles()


# ── 5. ORCHESTRA_HUB_ACP_MUX=0 Legacy Behavior Untouched ────────────────────


@pytest.mark.asyncio
async def test_hub_acp_mux_disabled_preserves_legacy_direct_behavior(tmp_path, monkeypatch):
    """When ORCHESTRA_HUB_ACP_MUX=0 (default), Hub Gemini uses direct AcpProfile and never touches personal mux."""
    _init_isolated_db(tmp_path, monkeypatch)
    oauth_home = tmp_path / "oauth-personal"
    oauth_home.mkdir(mode=0o700)
    relay_root = tmp_path / "t3-vps"
    relay_home = relay_root / "antigravity-home"
    relay_home.mkdir(parents=True, mode=0o700)
    work = tmp_path / "work"
    work.mkdir()

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", "0")
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _="": oauth_home.resolve())

    app_sid = "legacy-hub-neon"
    db.save_session({
        "id": app_sid,
        "name": "legacy-hub",
        "role": "orchestrator",
        "scope": str(work),
        "cwd": str(work),
        "model": HUB_NEON,
        "system_prompt": "",
        "backend_type": "antigravity",
        "status": "running",
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": "",
        "is_orchestrator": True,
        "color": "",
        "profile": "personal",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    })

    try:
        backend = _make_hub_backend(work, app_sid=app_sid, model=HUB_NEON)
        await backend.connect()
        assert backend._mux is None
        assert backend._owner is not None
        assert backend._owner.relay_spec is not None
        assert backend.survives_restart(target="web") is False

        # acp_mcp_turn_active MUST NOT attempt to connect to personal OAuth mux for Hub Gemini when flag=0.
        connect_called = False

        async def _forbid_connect(self, *args, **kwargs):
            nonlocal connect_called
            connect_called = True
            raise AssertionError("acp_mcp_turn_active must not connect to external mux when ORCHESTRA_HUB_ACP_MUX=0")

        monkeypatch.setattr(AcpMuxClient, "connect", _forbid_connect)
        assert await system_routes.acp_mcp_turn_active(app_sid, "tok-123", proof_verified=True) is False
        assert connect_called is False
    finally:
        await antigravity_acp.shutdown_profiles()


# ── 6. Deploy Unit & Cutover Script Contracts ────────────────────────────────


def test_deploy_unit_and_cutover_script_contracts():
    unit_path = REPO_ROOT / "deploy" / "agy-hub-mux.service"
    script_path = REPO_ROOT / "scripts" / "cutover_hub_acp_mux.sh"

    assert unit_path.is_file()
    unit_text = unit_path.read_text(encoding="utf-8")
    for required in (
        "AGY_ACP_MUX_MODE=hub-relay",
        "AGY_ACP_MUX_HOMES=/home/orchestra/.local/share/t3-vps/antigravity-home",
        "AGY_ACP_MUX_STATE_DB=/home/orchestra/.local/share/t3-vps/antigravity-home/.acp-mux-state.db",
        "ORCHESTRA_DB_PATH=/home/orchestra/.local/share/t3-vps/antigravity-home/.acp-mux-state.db",
        "After=network-online.target orchestra-hub-tunnel.service",
        "User=orchestra",
        "MemoryHigh=3G",
        "MemoryMax=4G",
        "OOMScoreAdjust=900",
        "KillMode=mixed",
        "Type=notify",
        "-m app.agy_acp_mux_daemon",
    ):
        assert required in unit_text, f"Missing {required!r} in deploy/agy-hub-mux.service"
    active_lines = [
        line.strip()
        for line in unit_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(line.startswith("PartOf=") for line in active_lines)

    assert script_path.is_file()
    assert bool(script_path.stat().st_mode & stat.S_IXUSR), "cutover_hub_acp_mux.sh must be executable"
    subprocess.run(["bash", "-n", str(script_path)], check=True)
    dry = subprocess.run(
        [str(script_path), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ORCHESTRA_HUB_ACP_MUX=1" in dry.stdout
    assert "ORCHESTRA_HUB_ACP_MUX=0" in dry.stdout
    assert "14G -> MemoryHigh=11G" in dry.stdout
    assert "kesha-bot-vps.service:    UNTOUCHED" in dry.stdout
    assert "agy-acp-mux.service:      UNTOUCHED" in dry.stdout
    assert "acp_session_bindings" in dry.stdout
    assert "acp_profile_epochs" in dry.stdout


@pytest.mark.asyncio
async def test_p0_relay_acp_state_migration_preserves_bound_hub_session_resume(tmp_path, monkeypatch):
    """P0-2 regression: reproduce 'Unbound ACP resume requires explicit new session' on
    empty/stale-epoch .acp-mux-state.db, migrate relay state from source orchestra.db,
    and verify live hub-relay AcpMux resumes the bound session with exact epoch & credential."""
    from types import SimpleNamespace
    import sqlite3
    from app import db, native_requests
    from app.acp_mux_policy import migrate_relay_acp_state

    relay_home = tmp_path / "relay-home"
    personal_home = tmp_path / "personal-home"
    relay_home.mkdir(mode=0o700)
    personal_home.mkdir(mode=0o700)
    source_db = tmp_path / "orchestra.db"
    target_db = relay_home / ".acp-mux-state.db"

    # 1. Seed source orchestra.db with BOTH a bound Hub Gemini relay session and a personal OAuth session.
    monkeypatch.setattr(db, "DB_PATH", source_db)
    native_requests._schema_initialized.clear()
    native_requests.schema()
    relay_epoch = native_requests.profile_epoch(relay_home)
    personal_epoch = native_requests.profile_epoch(personal_home)

    relay_owner_stub = SimpleNamespace(home=relay_home, epoch=relay_epoch)
    personal_owner_stub = SimpleNamespace(home=personal_home, epoch=personal_epoch)
    relay_cred = native_requests.AcpMcpCredential("relay-token-secret-xyz", replacement=False)
    personal_cred = native_requests.AcpMcpCredential("personal-token-secret-abc", replacement=False)

    native_requests.bind_session(
        relay_owner_stub, "native-hub-orch-1", "app-hub-orch-1", resume=False, mcp_credential=relay_cred,
    )
    native_requests.bind_session(
        personal_owner_stub, "native-kesha-1", "app-kesha-1", resume=False, mcp_credential=personal_cred,
    )

    # 2. Simulate the broken first-cutover state: target .acp-mux-state.db started empty
    #    and minted a DIFFERENT random epoch with 0 bindings!
    monkeypatch.setattr(db, "DB_PATH", target_db)
    native_requests._schema_initialized.clear()
    native_requests.schema()
    stale_target_epoch = native_requests.profile_epoch(relay_home)
    assert stale_target_epoch != relay_epoch

    stale_owner_stub = SimpleNamespace(home=relay_home, epoch=stale_target_epoch)
    with pytest.raises(ValueError, match="Unbound ACP resume requires explicit new session"):
        native_requests.bind_session(
            stale_owner_stub, "native-hub-orch-1", "app-hub-orch-1", resume=True,
        )

    # 3. Run migrate_relay_acp_state (read-only from source_db -> target_db) and verify counts & idempotency.
    summary = migrate_relay_acp_state(source_db, target_db, relay_home)
    assert summary["ok"] is True
    assert summary["source_epoch"] == relay_epoch
    assert summary["target_epoch"] == relay_epoch
    assert summary["source_bindings"] == 1
    assert summary["target_bindings"] == 1
    assert summary["source_credentials"] == 1
    assert summary["target_credentials"] == 1

    # Running a second time is 100% idempotent (0 new inserts, identical totals).
    summary2 = migrate_relay_acp_state(source_db, target_db, relay_home)
    assert summary2["inserted_bindings"] == 0
    assert summary2["inserted_credentials"] == 0
    assert summary2["target_bindings"] == 1
    assert summary2["target_credentials"] == 1

    # Personal OAuth rows MUST NOT leak into target .acp-mux-state.db!
    with sqlite3.connect(target_db) as conn:
        all_keys = {r[0] for r in conn.execute("SELECT profile_key FROM acp_session_bindings").fetchall()}
        assert all_keys == {native_requests.profile_key(relay_home)}
        assert native_requests.profile_key(personal_home) not in all_keys

    # 4. After migration, resuming the bound Hub Gemini session against target_db SUCCEEDS
    #    with exact persisted epoch AND exact persisted MCP credential!
    native_requests._schema_initialized.clear()
    migrated_epoch = native_requests.profile_epoch(relay_home)
    assert migrated_epoch == relay_epoch
    migrated_owner_stub = SimpleNamespace(home=relay_home, epoch=migrated_epoch)
    cred_after = native_requests.acp_mcp_credential(
        migrated_owner_stub, "native-hub-orch-1", "app-hub-orch-1",
    )
    assert cred_after.token == "relay-token-secret-xyz"
    assert cred_after.replacement is False
