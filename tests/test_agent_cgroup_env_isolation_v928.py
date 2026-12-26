"""Cgroup fixtures isolate live runner state and direct writes between tests."""
import os

import pytest

from app.agent_cgroups import agent_process_options
from tests.conftest import _AGENT_CGROUP_VARS, _restore_agent_cgroup_env


def test_a_test_leaves_cgroup_vars_set_directly():
    for name in _AGENT_CGROUP_VARS:
        os.environ[name] = "leak"


def test_b_next_test_starts_without_live_or_previous_test_state():
    assert all(name not in os.environ for name in _AGENT_CGROUP_VARS)


def test_inherited_required_state_is_isolated_and_restored(monkeypatch):
    inherited = {
        "ORCHESTRA_AGENT_CGROUP_REQUIRED": "1",
        "ORCHESTRA_AGENT_ROOT": "/unavailable-test-root",
        "ORCHESTRA_AGENT_JOB_CGROUP": "/unavailable-test-root/jobs",
    }
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)
    fixture = _restore_agent_cgroup_env.__wrapped__()
    next(fixture)
    try:
        assert all(name not in os.environ for name in _AGENT_CGROUP_VARS)
        assert "preexec_fn" in agent_process_options()
        os.environ["ORCHESTRA_AGENT_CGROUP_REQUIRED"] = "test-direct-write"
        os.environ["ORCHESTRA_AGENT_CGROUP"] = "/test-direct-write"
    finally:
        with pytest.raises(StopIteration):
            next(fixture)
    assert {name: os.environ.get(name) for name in _AGENT_CGROUP_VARS} == {
        name: inherited.get(name) for name in _AGENT_CGROUP_VARS
    }


def test_explicit_required_group_still_refuses_provider_launch(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_AGENT_CGROUP", raising=False)
    monkeypatch.setenv("ORCHESTRA_AGENT_CGROUP_REQUIRED", "1")
    with pytest.raises(RuntimeError, match="delegated agent cgroup is unavailable"):
        agent_process_options()


def test_acp_worker_cgroup_placement_and_discovery(tmp_path, monkeypatch):
    import subprocess
    import sys
    from types import SimpleNamespace

    from app import acp_mux, agent_cgroups

    # 1. Discovery from fake orchestra.service cgroup tree when env vars are absent.
    cg_root = tmp_path / "cgroup"
    workers = cg_root / "system.slice" / "orchestra.service" / "agents" / "workers"
    workers.mkdir(parents=True)
    procs_file = workers / "cgroup.procs"
    procs_file.write_text("", encoding="utf-8")
    proc_cg = tmp_path / "proc_self_cgroup"
    proc_cg.write_text("0::/system.slice/orchestra.service/orchestra-api\n", encoding="utf-8")

    monkeypatch.delenv("ORCHESTRA_AGENT_CGROUP", raising=False)
    monkeypatch.delenv("ORCHESTRA_AGENT_ROOT", raising=False)
    assert agent_cgroups.ensure_worker_cgroup(proc_cgroup=proc_cg, root=cg_root) == workers

    # Standalone mux service (outside orchestra.service) returns None -> no-op.
    standalone_cg = tmp_path / "proc_standalone_cgroup"
    standalone_cg.write_text("0::/system.slice/agy-hub-mux.service\n", encoding="utf-8")
    assert agent_cgroups.ensure_worker_cgroup(proc_cgroup=standalone_cg, root=cg_root) is None
    assert agent_cgroups.acp_worker_process_options(proc_cgroup=standalone_cg, root=cg_root) == {}

    # 2. Spawning a subprocess with acp_worker_process_options writes child PID into agents/workers/cgroup.procs.
    monkeypatch.setenv("ORCHESTRA_AGENT_CGROUP", str(workers))
    opts = agent_cgroups.acp_worker_process_options()
    assert "preexec_fn" in opts
    proc = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        check=True,
        capture_output=True,
        text=True,
        **opts,
    )
    child_pid = proc.stdout.strip()
    assert child_pid.isdigit()
    assert procs_file.read_text(encoding="utf-8").strip() == child_pid

    # 3. Post-spawn defense-in-depth placement in app/acp_mux.py writes owner.process.pid into agents/workers.
    procs_file.write_text("", encoding="utf-8")
    fake_owner = SimpleNamespace(process=SimpleNamespace(pid=987654321, returncode=None))
    assert acp_mux._ensure_acp_worker_isolation(fake_owner) is True
    assert procs_file.read_text(encoding="utf-8").strip() == "987654321"


@pytest.mark.asyncio
async def test_acp_profile_start_applies_worker_cgroup_only_when_isolated(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from app import antigravity_acp, backend_antigravity

    workers = tmp_path / "workers"
    workers.mkdir()
    (workers / "cgroup.procs").write_text("", encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_AGENT_CGROUP", str(workers))
    monkeypatch.setattr(backend_antigravity, "_ensure_relay_profile", lambda _h: None)
    monkeypatch.setattr(
        backend_antigravity,
        "relay_cli_environment",
        lambda _h, _s: {"HOME": str(tmp_path)},
    )

    captured: list[dict] = []

    class _FakeProc:
        pid = 424242
        returncode = None
        stdin = AsyncMock()
        stdout = AsyncMock()
        stderr = AsyncMock()

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return 0

    async def _fake_exec(*cmd, **kwargs):
        captured.append(kwargs)
        raise OSError("stop-after-capture")

    monkeypatch.setattr(antigravity_acp.asyncio, "create_subprocess_exec", _fake_exec)
    relay_spec = {"binary_path": "/usr/bin/antigravity", "gateway_url": "http://127.0.0.1:9999"}

    # In-process profile (_isolate_worker_cgroup=True default) receives preexec_fn.
    prof1 = antigravity_acp.AcpProfile(tmp_path, relay_spec=relay_spec)
    monkeypatch.setattr(prof1, "_check_settings", lambda: None)
    with pytest.raises(antigravity_acp.AcpError):
        await prof1.start()
    assert len(captured) == 1
    assert callable(captured[0].get("preexec_fn"))

    # Standalone mux profile (_isolate_worker_cgroup=False) does NOT inject preexec_fn.
    prof2 = antigravity_acp.AcpProfile(tmp_path, relay_spec=relay_spec)
    prof2._isolate_worker_cgroup = False
    monkeypatch.setattr(prof2, "_check_settings", lambda: None)
    with pytest.raises(antigravity_acp.AcpError):
        await prof2.start()
    assert len(captured) == 2
    assert "preexec_fn" not in captured[1]


def _make_fake_service_tree(tmp_path):
    cg_root = tmp_path / "cgroup"
    service = cg_root / "system.slice" / "orchestra.service"
    api = service / "orchestra-api"
    agents = service / "agents"
    workers = agents / "workers"
    for cg in (api, agents, workers):
        cg.mkdir(parents=True)
        (cg / "memory.min").write_text("0", encoding="utf-8")
        (cg / "memory.low").write_text("0", encoding="utf-8")
        (cg / "memory.swap.max").write_text("max", encoding="utf-8")
        (cg / "cpu.weight").write_text("100", encoding="utf-8")
    (api / "cgroup.procs").write_text("", encoding="utf-8")
    (api / "memory.swap.current").write_text("0", encoding="utf-8")
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    return cg_root, service, api, agents, workers, proc_root


def _write_proc_entry(proc_root, pid: int, comm: str, cmdline: str, swap_kb: int = 0):
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(cmdline.encode("utf-8").replace(b" ", b"\x00"))
    (pdir / "status").write_text(f"Name:\t{comm}\nVmSwap:\t{swap_kb} kB\n", encoding="utf-8")


def test_apply_controller_subgroup_limits_noop_outside_orchestra_api(tmp_path):
    from app import agent_cgroups

    cg_root, _service, _api, _agents, _workers, proc_root = _make_fake_service_tree(tmp_path)
    proc_cg = tmp_path / "proc_self_cgroup"
    proc_cg.write_text("0::/user.slice/user-1000.slice/session-1.scope\n", encoding="utf-8")
    res = agent_cgroups.apply_controller_subgroup_limits(proc_cgroup=proc_cg, root=cg_root, proc_root=proc_root)
    assert res["applied"] == {}
    assert "scope" in res["skipped"]
    assert res["errors"] == {}


def test_apply_controller_subgroup_limits_clean_and_env_overrides(tmp_path):
    from app import agent_cgroups

    cg_root, _service, api, agents, workers, proc_root = _make_fake_service_tree(tmp_path)
    (agents / "memory.swap.max").write_text("1073741824", encoding="utf-8")
    (workers / "memory.swap.max").write_text("1073741824", encoding="utf-8")
    (agents / "memory.min").write_text("999", encoding="utf-8")
    (workers / "memory.low").write_text("999", encoding="utf-8")
    _write_proc_entry(proc_root, 1000, "python", "/usr/bin/python -m uvicorn app.main:app --fd 3", swap_kb=0)
    (api / "cgroup.procs").write_text("1000\n", encoding="utf-8")
    proc_cg = tmp_path / "proc_self_cgroup"
    proc_cg.write_text("0::/system.slice/orchestra.service/orchestra-api\n", encoding="utf-8")

    # Defaults: orchestra-api protected (1G/3G/swap=0/weight=400), agents & workers uncapped (0/0/max/weight=50).
    res = agent_cgroups.apply_controller_subgroup_limits(proc_cgroup=proc_cg, root=cg_root, proc_root=proc_root, env={})
    assert res["errors"] == {}
    assert res["skipped"] == {}
    assert (api / "memory.min").read_text(encoding="utf-8") == str(1024 ** 3)
    assert (api / "memory.low").read_text(encoding="utf-8") == str(3 * 1024 ** 3)
    assert (api / "memory.swap.max").read_text(encoding="utf-8") == "0"
    assert (api / "cpu.weight").read_text(encoding="utf-8") == "400"
    for cg in (agents, workers):
        assert (cg / "memory.min").read_text(encoding="utf-8") == "0"
        assert (cg / "memory.low").read_text(encoding="utf-8") == "0"
        assert (cg / "memory.swap.max").read_text(encoding="utf-8") == "max"
        assert (cg / "cpu.weight").read_text(encoding="utf-8") == "50"

    # Env overrides take effect cleanly.
    res_override = agent_cgroups.apply_controller_subgroup_limits(
        proc_cgroup=proc_cg,
        root=cg_root,
        proc_root=proc_root,
        env={
            "ORCHESTRA_API_MEMORY_MIN": "512M",
            "ORCHESTRA_API_MEMORY_LOW": "2G",
            "ORCHESTRA_API_MEMORY_SWAP_MAX": "256M",
            "ORCHESTRA_API_CPU_WEIGHT": "500",
            "ORCHESTRA_AGENTS_CPU_WEIGHT": "25",
        },
    )
    assert res_override["errors"] == {}
    assert (api / "memory.min").read_text(encoding="utf-8") == str(512 * 1024 ** 2)
    assert (api / "memory.low").read_text(encoding="utf-8") == str(2 * 1024 ** 3)
    assert (api / "memory.swap.max").read_text(encoding="utf-8") == str(256 * 1024 ** 2)
    assert (api / "cpu.weight").read_text(encoding="utf-8") == "500"
    assert (agents / "cpu.weight").read_text(encoding="utf-8") == "25"
    assert (workers / "cpu.weight").read_text(encoding="utf-8") == "25"


def test_apply_controller_subgroup_limits_skips_swap_zero_on_gate_failure(tmp_path):
    from app import agent_cgroups

    cg_root, _service, api, agents, workers, proc_root = _make_fake_service_tree(tmp_path)
    (api / "memory.swap.max").write_text("max", encoding="utf-8")
    _write_proc_entry(proc_root, 1000, "python", "/usr/bin/python -m uvicorn app.main:app --fd 3", swap_kb=0)
    _write_proc_entry(proc_root, 2001, "antigravity", "/opt/bin/antigravity acp", swap_kb=100 * 1024)
    (api / "cgroup.procs").write_text("1000\n2001\n", encoding="utf-8")
    (api / "memory.swap.current").write_text(str(100 * 1024 ** 2), encoding="utf-8")
    proc_cg = tmp_path / "proc_self_cgroup"
    proc_cg.write_text("0::/system.slice/orchestra.service/orchestra-api\n", encoding="utf-8")

    # Heavy offender blocks orchestra-api/memory.swap.max=0 while keeping positive floors & uncapped workers.
    res_heavy = agent_cgroups.apply_controller_subgroup_limits(
        proc_cgroup=proc_cg, root=cg_root, proc_root=proc_root, env={},
    )
    assert "orchestra-api/memory.swap.max" in res_heavy["skipped"]
    assert "heavy non-controller" in res_heavy["skipped"]["orchestra-api/memory.swap.max"]
    assert (api / "memory.swap.max").read_text(encoding="utf-8") == "max"
    assert (api / "memory.min").read_text(encoding="utf-8") == str(1024 ** 3)
    assert (api / "memory.low").read_text(encoding="utf-8") == str(3 * 1024 ** 3)
    assert (api / "cpu.weight").read_text(encoding="utf-8") == "400"
    assert (workers / "memory.swap.max").read_text(encoding="utf-8") == "max"
    assert (agents / "cpu.weight").read_text(encoding="utf-8") == "50"

    # Non-controller swap > 512 MiB without heavy name also blocks memory.swap.max=0.
    _write_proc_entry(proc_root, 3003, "helper_blob", "/usr/bin/helper", swap_kb=600 * 1024)
    (api / "cgroup.procs").write_text("1000\n3003\n", encoding="utf-8")
    (api / "memory.swap.current").write_text(str(600 * 1024 ** 2), encoding="utf-8")
    res_swap = agent_cgroups.apply_controller_subgroup_limits(
        proc_cgroup=proc_cg, root=cg_root, proc_root=proc_root, env={},
    )
    assert "orchestra-api/memory.swap.max" in res_swap["skipped"]
    assert "exceeds 512.0 MiB gate" in res_swap["skipped"]["orchestra-api/memory.swap.max"]
    assert (api / "memory.swap.max").read_text(encoding="utf-8") == "max"

    # Historical unmigrated cgroup v2 swap charge (>512 MiB) with 0 heavy procs and
    # low resident non-controller VmSwap MUST pass and report residual_migrated_swap_mib.
    _write_proc_entry(proc_root, 4004, "ssh", "ssh -N -D 127.0.0.1:40000", swap_kb=11 * 1024)
    (api / "cgroup.procs").write_text("1000\n4004\n", encoding="utf-8")
    (api / "memory.swap.current").write_text(str(1075 * 1024 ** 2), encoding="utf-8")
    res_residual = agent_cgroups.apply_controller_subgroup_limits(
        proc_cgroup=proc_cg, root=cg_root, proc_root=proc_root, env={},
    )
    assert res_residual["skipped"] == {}
    assert res_residual["errors"] == {}
    assert res_residual["residual_migrated_swap_mib"] == pytest.approx(1064.0, abs=0.1)
    assert (api / "memory.swap.max").read_text(encoding="utf-8") == "0"
