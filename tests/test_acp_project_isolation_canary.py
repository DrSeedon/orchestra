"""Offline child lifecycle tests for opt-in project ACP homes."""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import acp_mux_policy as policy, antigravity_acp as acp, db, hub_relay
from app.runtime_registry import RuntimeReadinessContext, get_runtime

MODEL = "hub-gemini-4-neon"
PREFIX = "ORCHESTRA_ACP_ISOLATED_"


class Child:
    pid = 123456

    def __init__(self):
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.exited = asyncio.Event()

    async def wait(self):
        self.returncode = -15
        self.exited.set()
        return self.returncode


@pytest_asyncio.fixture
async def rig(tmp_path, monkeypatch):
    db.init_db()
    for key in ("IDLE_TTL_S", "RSS_RECYCLE_MIB", "MAX_SWAP_PCT", "MAX_PSI_SOME10"):
        monkeypatch.delenv(PREFIX + key, raising=False)
    projects = [tmp_path / f"project-{suffix}" for suffix in "abc"]
    monkeypatch.setenv(PREFIX + "PROJECTS", ",".join(map(str, projects)))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    spec = hub_relay.relay_cli_spec("antigravity")
    binary = Path(spec["binary_path"])
    binary.parent.mkdir(parents=True)
    binary.touch()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(acp, "monotonic", lambda: clock.now, raising=False)
    monkeypatch.setattr(policy, "host_memory_pressure", lambda: (0, 0), raising=False)
    monkeypatch.setattr(policy, "process_rss_mib", lambda pid: 64, raising=False)
    monkeypatch.setattr(acp.os, "killpg", lambda *_: None)
    spawn = AsyncMock(side_effect=lambda *args, **kwargs: Child())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(acp.AcpProfile, "request", AsyncMock(return_value={"protocolVersion": 1}))
    owners = [
        acp.get_profile(policy.mux_home_for_session({"scope": str(p), "model": MODEL}), relay_spec=spec)
        for p in projects
    ]
    shared = acp.get_profile(Path(spec["relay_home"]), relay_spec=spec)
    personal = acp.get_profile(tmp_path / "personal")
    try:
        yield SimpleNamespace(owners=owners, shared=shared, personal=personal, clock=clock,
                              scope=str(projects[0]), spawn=spawn, spec=spec)
    finally:
        await acp.shutdown_profiles()


@pytest.mark.asyncio
async def test_busy_until_every_activity_and_detached_lease_settles(rig):
    owner = rig.owners[0]
    owner.process = Child()
    assert owner.is_safely_idle()
    rig.clock.now += 1
    async with owner.turn_slot(SimpleNamespace(session_id="sid")):
        assert not owner.is_safely_idle()
        assert owner.last_activity_at == rig.clock.now
        rig.clock.now += 1
        owner._note_prompt_activity("sid", "session/request_permission", {})
        assert owner.last_activity_at == rig.clock.now
        rig.clock.now += 1
    assert owner.last_activity_at == rig.clock.now
    for mapping in (owner.listeners, owner._pending, owner._started_prompts, owner._open_tools,
                    owner.permission_handlers, owner._late_prompts, owner.mux_idle_tasks, owner.mux_leases):
        mapping["sid"] = {"tool"}
        assert not owner.is_safely_idle()
        rig.clock.now += 1
        mapping.pop("sid")
    assert owner.last_activity_at == rig.clock.now
    for pending in (owner.uncertain_sessions, owner._quarantined_slots, owner._client_tasks):
        pending.add("sid")
        assert not owner.is_safely_idle()
        pending.clear()
    async with owner._setup_lock:
        assert not owner.is_safely_idle()
    assert owner.is_safely_idle()


@pytest.mark.asyncio
async def test_ttl_boundary_preserves_busy_and_shared_children_and_restarts(rig):
    idle, busy, recent = rig.owners
    for owner in (*rig.owners, rig.personal, rig.shared):
        owner.process = Child()
    generation = idle.transport_generation
    busy.active_turn_count = 1
    rig.clock.now += 1799
    recent._note_prompt_activity("sid", "session/update", {})
    await acp.sweep_isolated_profiles()
    assert idle.process.returncode is None
    rig.clock.now += 1
    await acp.sweep_isolated_profiles()
    assert idle.process.returncode is not None
    assert all(o.process.returncode is None for o in (busy, recent, rig.shared, rig.personal))
    stats = acp.isolated_profile_stats()
    assert stats["live"] == 2 and stats["evictions"] == 1
    assert sorted(p["idle_seconds"] for p in stats["profiles"] if p["live"]) == [1, 1800]
    assert rig.scope not in str(stats)
    await idle.start()
    assert idle.transport_generation != generation and idle.process.returncode is None
    assert rig.spawn.await_args.kwargs["cwd"] == str(idle.home)
    assert idle.last_activity_at == rig.clock.now


@pytest.mark.asyncio
async def test_high_rss_defers_until_idle_and_logs_only_hash(rig, monkeypatch, caplog):
    monkeypatch.setattr(policy, "process_rss_mib", lambda pid: 1300)
    idle, busy, _ = rig.owners
    for owner in (idle, busy, rig.shared, rig.personal):
        owner.process = Child()
    busy.permission_handlers["sid"] = object()
    with caplog.at_level(logging.INFO, logger=acp.__name__):
        await acp.sweep_isolated_profiles()
    assert idle.process.returncode is not None
    assert all(o.process.returncode is None for o in (busy, rig.shared, rig.personal))
    assert "profile_hash=" in caplog.text and "rss_mib=1300" in caplog.text
    assert "idle_seconds=" in caplog.text and str(idle.home) not in caplog.text
    busy.permission_handlers.clear()
    await acp.sweep_isolated_profiles()
    assert busy.process.returncode is not None
    assert acp.isolated_profile_stats()["recycles"] == 2


def test_linux_proc_metrics_are_independent_and_optional(tmp_path):
    mem = tmp_path / "meminfo"
    pressure = tmp_path / "pressure"
    pressure.mkdir()
    status = tmp_path / "123" / "status"
    status.parent.mkdir()
    assert policy.host_memory_pressure(tmp_path) == (None, None)
    assert policy.process_rss_mib(123, tmp_path) is None
    status.write_text("VmSize: 4000000 kB\nVmRSS:\t1257984 kB\n")
    mem.write_text("SwapTotal: 400 kB\nSwapFree: 80 kB\n")
    psi = pressure / "memory"
    psi.write_text("full avg10=1.0 avg60=2\nsome avg10=28.74 avg60=1.0 total=1\n")
    assert policy.host_memory_pressure(tmp_path) == (80, 28.74)
    assert policy.process_rss_mib(123, tmp_path) == 1228.5
    mem.write_text("SwapTotal: 0 kB\nSwapFree: 0 kB\n")
    assert policy.host_memory_pressure(tmp_path) == (None, 28.74)
    psi.write_text("some avg10=nan\n")
    status.write_text("VmRSS: invalid kB\n")
    assert policy.host_memory_pressure(tmp_path) == (None, None)
    assert policy.process_rss_mib(123, tmp_path) is None


@pytest.mark.asyncio
async def test_pressure_reclaims_oldest_first_then_resamples(rig, monkeypatch):
    newest, oldest, incoming = rig.owners
    for owner in (newest, oldest, rig.shared):
        owner.process = Child()
    oldest.last_activity_at -= 50
    samples = iter([(85, 10), (65, 12)])
    monkeypatch.setattr(policy, "host_memory_pressure", lambda: next(samples))
    await incoming.start()
    assert oldest.process.returncode is not None
    assert newest.process.returncode is None and rig.shared.process.returncode is None
    assert rig.spawn.await_args.kwargs["cwd"] == str(incoming.home)
    stats = acp.isolated_profile_stats()
    assert stats["swap_used_pct"] == 65 and stats["psi_some10"] == 12
    assert stats["recycles"] == 1 and stats["live"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("sample,reason", [((80, None), "swap"), ((None, 26), "PSI")])
async def test_pressure_blocks_another_child_without_fallback_and_allows_retry(rig, monkeypatch, sample, reason):
    busy, idle, incoming = rig.owners
    busy.process, idle.process = Child(), Child()
    busy.mux_leases["sid"] = object()
    monkeypatch.setattr(policy, "host_memory_pressure", lambda: sample)
    await busy.start()  # A live transport needs no new admission.
    with pytest.raises(acp.AcpError, match=reason):
        await incoming.start()
    rig.spawn.assert_not_awaited()
    assert busy.process.returncode is None and idle.process.returncode is not None
    assert rig.shared.process is None
    monkeypatch.setattr(policy, "host_memory_pressure", lambda: (None, None))
    await incoming.start()
    assert rig.spawn.await_args.kwargs["cwd"] == str(incoming.home)


@pytest.mark.asyncio
async def test_first_child_can_start_under_pressure_but_concurrent_second_cannot(rig, monkeypatch):
    monkeypatch.setattr(policy, "host_memory_pressure", lambda: (99, 99))
    first, second, _ = rig.owners

    async def spawn(*args, **kwargs):
        await asyncio.sleep(0)
        return Child()

    rig.spawn.side_effect = spawn
    async with first.turn_slot(SimpleNamespace(session_id="a")), second.turn_slot(SimpleNamespace(session_id="b")):
        outcomes = await asyncio.gather(first.start(), second.start(), return_exceptions=True)
    assert sum(isinstance(item, acp.AcpError) for item in outcomes) == 1
    assert outcomes.count(None) == 1
    rig.spawn.assert_awaited_once()


@pytest.mark.asyncio
async def test_zero_disables_each_limit(rig, monkeypatch):
    for key in ("IDLE_TTL_S", "RSS_RECYCLE_MIB", "MAX_SWAP_PCT", "MAX_PSI_SOME10"):
        monkeypatch.setenv(PREFIX + key, "0")
    monkeypatch.setattr(policy, "host_memory_pressure", lambda: (99, 99))
    monkeypatch.setattr(policy, "process_rss_mib", lambda pid: 2000)
    idle, incoming, _ = rig.owners
    idle.process = Child()
    rig.clock.now += 4000
    await incoming.start()
    await acp.sweep_isolated_profiles()
    assert idle.process.returncode is None and incoming.process.returncode is None


@pytest.mark.asyncio
async def test_periodic_sweep_and_shutdown(rig, monkeypatch):
    monkeypatch.setattr(acp, "_ISOLATED_SWEEP_S", 0.01)
    owner = rig.owners[0]
    await owner.start()
    reaper = acp._isolated_reaper
    rig.clock.now += 1800
    await asyncio.wait_for(owner.process.exited.wait(), 2)
    await acp.shutdown_profiles()
    assert reaper.done() and acp._isolated_reaper is None


@pytest.mark.asyncio
async def test_runtime_readiness_follows_scope_and_rejects_par_only_install(rig):
    readiness = get_runtime("antigravity").readiness
    rig.shared.models = {"unrelated"}
    rig.owners[0].models = {hub_relay.relay_underlying_model(MODEL)}
    context = RuntimeReadinessContext(MODEL, scope=rig.scope)
    assert (await readiness(context)).catalog_ready
    assert not (await readiness(RuntimeReadinessContext(MODEL))).catalog_ready
    Path(rig.spec["binary_path"]).rename(rig.spec["acp_server_path"])
    result = await readiness(context)
    assert not result.credentials_ready and not result.catalog_ready
    rig.spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_par_launch_fails_closed(rig):
    with pytest.raises(acp.AcpError, match="--gemini-dir"):
        await rig.owners[0].start(executable=rig.spec["acp_server_path"])
    rig.spawn.assert_not_awaited()
