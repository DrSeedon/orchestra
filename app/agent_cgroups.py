"""Place external agent commands in the delegated, resource-limited cgroup."""

from __future__ import annotations

import os
import logging
import subprocess
from pathlib import Path


# Fixed shares of the service limits, independent of current usage, so every startup
# (and any re-run) yields the same values. high=75% throttles agents while the API and
# orchestrators keep >= 25% of service.high; max=87.5% keeps the emergency margin
# between the two limits for the API side.
AGENTS_MEMORY_HIGH_SHARE = 0.75
AGENTS_MEMORY_MAX_SHARE = 0.875
# Long-running run jobs get half of each agents limit in a sibling leaf. Their
# memory.high throttles the job before it can push agent CLI processes to the
# agents parent limit; memory.max confines an eventual OOM to the jobs group.
AGENT_JOBS_MEMORY_HIGH_SHARE = 0.5
AGENT_JOBS_MEMORY_MAX_SHARE = 0.5
# Agents may use at most a quarter of available host/service swap, with a 1 GiB ceiling.
AGENTS_SWAP_MAX_SHARE = 0.25
AGENTS_SWAP_MAX_CAP_BYTES = 1024 ** 3
AGENT_OOM_SCORE_ADJ = 1000
HOST_MEMINFO_PATH = Path("/proc/meminfo")
OOM_SCORE_ADJ_PATH = Path("/proc/self/oom_score_adj")
logger = logging.getLogger(__name__)


def _balancer_enabled() -> bool:
    return os.environ.get("ORCHESTRA_WORKFLOW_BALANCER_ENABLED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def _systemd_delegate_enabled() -> bool | None:
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=Delegate", "orchestra.service"],
            check=True, capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("cannot confirm systemd cgroup delegation: %s", error)
        return None
    value = next((line.partition("=")[2].strip().lower()
                  for line in result.stdout.splitlines()
                  if line.startswith("Delegate=")), "")
    if value in {"yes", "true", "1"}:
        return True
    if value in {"no", "false", "0"}:
        return False
    logger.warning("systemctl returned an unknown Delegate value %r", result.stdout.strip())
    return None


def initialize_agent_cgroup() -> tuple[Path | None, str, bool]:
    """Configure isolation when enabled; tolerate hosts without systemd delegation."""
    for name in (
        "ORCHESTRA_AGENT_CGROUP", "ORCHESTRA_AGENT_JOB_CGROUP",
        "ORCHESTRA_AGENT_ROOT", "ORCHESTRA_AGENT_CGROUP_REQUIRED",
    ):
        os.environ.pop(name, None)

    if not _balancer_enabled():
        reason = "disabled by ORCHESTRA_WORKFLOW_BALANCER_ENABLED"
        logger.warning("workflow balancer disabled: %s", reason)
        return None, reason, False

    delegated = _systemd_delegate_enabled()
    if delegated is False:
        reason = "systemd Delegate=no"
        logger.warning("workflow balancer disabled: %s", reason)
        return None, reason, False

    try:
        agents = configure_agent_cgroup()
    except (OSError, RuntimeError, ValueError) as error:
        reason = str(error)
        os.environ["ORCHESTRA_AGENT_CGROUP_REQUIRED"] = "1"
        if delegated is True:
            logger.error("dynamic workflow cgroup setup failed with Delegate=yes: %s", error)
        else:
            logger.error("dynamic workflow cgroup setup failed; delegation state is unknown: %s", error)
        return None, reason, True

    os.environ["ORCHESTRA_AGENT_ROOT"] = str(agents)
    os.environ["ORCHESTRA_AGENT_CGROUP"] = str(agents / "workers")
    os.environ["ORCHESTRA_AGENT_JOB_CGROUP"] = str(agents / "jobs")
    os.environ["ORCHESTRA_AGENT_CGROUP_REQUIRED"] = "1"
    return agents, "", True


def delegated_service_cgroup(proc_cgroup: Path = Path("/proc/self/cgroup"), root: Path = Path("/sys/fs/cgroup")) -> Path:
    for line in proc_cgroup.read_text().splitlines():
        if line.startswith("0::"):
            current = root / line[3:].lstrip("/")
            for candidate in (current, *current.parents):
                if candidate.name == "orchestra.service":
                    return candidate
            break
    raise RuntimeError("current process is not inside orchestra.service cgroup")


def _read_limit(path: Path) -> int:
    value = path.read_text().strip()
    if value == "max":
        raise RuntimeError(f"unbounded parent cgroup limit: {path}")
    return int(value)


def _read_swap_total(path: Path | None = None) -> int:
    path = path or HOST_MEMINFO_PATH
    for line in path.read_text().splitlines():
        name, separator, value = line.partition(":")
        if name == "SwapTotal" and separator:
            fields = value.split()
            if len(fields) == 2 and fields[1] == "kB":
                return int(fields[0]) * 1024
    raise RuntimeError(f"cannot read SwapTotal from {path}")


def _agents_swap_max(service: Path) -> int:
    host_swap = _read_swap_total()
    service_swap_path = service / "memory.swap.max"
    if not service_swap_path.exists():
        raise RuntimeError(f"memory swap controller unavailable: {service_swap_path}")
    service_swap_value = service_swap_path.read_text().strip()
    service_swap = host_swap if service_swap_value == "max" else int(service_swap_value)
    available_swap = min(host_swap, service_swap)
    return min(AGENTS_SWAP_MAX_CAP_BYTES, int(available_swap * AGENTS_SWAP_MAX_SHARE))


def _read_weight(path: Path, prefix: str = "") -> int:
    value = path.read_text().split()
    if prefix:
        value = [item for item in value if item != prefix]
    return int(value[-1])


def _move_processes(source_group: Path, destination_group: Path) -> None:
    source = source_group / "cgroup.procs"
    destination = destination_group / "cgroup.procs"
    while True:
        try:
            pids = [int(value) for value in source.read_text().split()]
        except OSError as error:
            raise RuntimeError(f"cannot read delegated service processes: {error}") from error
        if not pids:
            return
        moved = False
        for pid in pids:
            try:
                destination.write_text(str(pid))
            except ProcessLookupError:
                moved = True
            except OSError as error:
                if error.errno != 3:
                    raise RuntimeError(f"cannot move service process {pid} to orchestra-api: {error}") from error
                moved = True
            else:
                moved = True
        if not moved:
            raise RuntimeError("delegated service cgroup did not make progress while evacuating processes")


def configure_agent_cgroup(service: Path | None = None) -> Path:
    service = service or delegated_service_cgroup()
    _move_processes(service, service / "orchestra-api")
    controllers = set((service / "cgroup.controllers").read_text().split())
    required = {"cpu", "io", "memory"}
    if not required.issubset(controllers):
        raise RuntimeError(f"delegated cgroup controllers missing: {sorted(required - controllers)}")
    subtree = service / "cgroup.subtree_control"
    enabled = set(subtree.read_text().split())
    missing = required - enabled
    if missing:
        with subtree.open("w") as stream:
            stream.write(" ".join(f"+{name}" for name in sorted(missing)))
    agents = service / "agents"
    agents.mkdir(exist_ok=True)
    workers = agents / "workers"
    workers.mkdir(exist_ok=True)
    jobs = agents / "jobs"
    jobs.mkdir(exist_ok=True)
    # agents becomes an internal node (per-workflow groups need memory accounting),
    # so every process must live in a leaf beneath it.
    if (agents / "cgroup.procs").exists():
        _move_processes(agents, workers)
    agents_subtree = agents / "cgroup.subtree_control"
    if not required.issubset(set(agents_subtree.read_text().split()) if agents_subtree.exists() else set()):
        agents_subtree.write_text(" ".join(f"+{name}" for name in sorted(required)))
    cpu_weight = max(1, _read_weight(service / "cpu.weight") // 2)
    io_weight = max(1, _read_weight(service / "io.weight", "default") // 2)
    values = {
        "cpu.weight": str(cpu_weight),
        "io.weight": f"default {io_weight}",
        "memory.high": str(int(_read_limit(service / "memory.high") * AGENTS_MEMORY_HIGH_SHARE)),
        "memory.max": str(int(_read_limit(service / "memory.max") * AGENTS_MEMORY_MAX_SHARE)),
    }
    try:
        values["memory.swap.max"] = str(_agents_swap_max(service))
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning("agent swap limit unavailable; continuing without it: %s", error)
    for name, value in values.items():
        path = agents / name
        try:
            if path.exists() and path.read_text().strip() == value:
                continue
            path.write_text(value)
        except OSError as error:
            if name != "memory.swap.max":
                raise
            logger.warning("agent swap limit could not be applied; continuing without it: %s", error)
    job_limits = {
        "memory.high": str(int(int(values["memory.high"]) * AGENT_JOBS_MEMORY_HIGH_SHARE)),
        "memory.max": str(int(int(values["memory.max"]) * AGENT_JOBS_MEMORY_MAX_SHARE)),
    }
    for name, value in job_limits.items():
        path = jobs / name
        if not path.exists() or path.read_text().strip() != value:
            path.write_text(value)
    return agents


def move_current_process(cgroup: str | None = None) -> None:
    target = cgroup or os.environ.get("ORCHESTRA_AGENT_CGROUP", "")
    if target:
        (Path(target) / "cgroup.procs").write_text(str(os.getpid()))


def set_agent_oom_score_adj() -> None:
    OOM_SCORE_ADJ_PATH.write_text(str(AGENT_OOM_SCORE_ADJ))


def _move_subprocess_before_exec() -> None:
    set_agent_oom_score_adj()
    target = os.environ.get("ORCHESTRA_AGENT_CGROUP", "")
    if not target:
        return
    fd = os.open(Path(target) / "cgroup.procs", os.O_WRONLY)
    try:
        os.write(fd, str(os.getpid()).encode())
    finally:
        os.close(fd)


def enter_workflow_cgroup(run_id: str) -> Path | None:
    """Move this runner into its own leaf under agents so its memory is measurable alone."""
    root = os.environ.get("ORCHESTRA_AGENT_ROOT", "")
    if not root:
        return None
    group = Path(root) / f"workflow-{run_id}"
    try:
        group.mkdir(exist_ok=True)
        (group / "cgroup.procs").write_text(str(os.getpid()))
    except OSError:
        return None
    os.environ["ORCHESTRA_AGENT_CGROUP"] = str(group)
    return group


def leave_workflow_cgroup(group: Path | None) -> None:
    if group is not None:
        try:
            group.rmdir()
        except OSError:
            pass


def ensure_worker_cgroup(
    *,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
) -> Path | None:
    """Resolve and verify a writable delegated `agents/workers` cgroup if available."""
    candidates: list[Path] = []
    if env_cg := os.environ.get("ORCHESTRA_AGENT_CGROUP", "").strip():
        candidates.append(Path(env_cg))
    if env_root := os.environ.get("ORCHESTRA_AGENT_ROOT", "").strip():
        candidates.append(Path(env_root) / "workers")
    try:
        service = delegated_service_cgroup(proc_cgroup=proc_cgroup, root=root)
    except (OSError, RuntimeError):
        service = None
    if service is not None:
        candidates.append(service / "agents" / "workers")

    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if not candidate.exists():
            try:
                if candidate.parent.exists() and os.access(candidate.parent, os.W_OK):
                    candidate.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
        procs = candidate / "cgroup.procs"
        if procs.exists() and os.access(procs, os.W_OK):
            return candidate
    return None


def move_pid_to_worker_cgroup(
    pid: int,
    target: Path | None = None,
    *,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
) -> bool:
    """Place an existing child PID into the isolated `agents/workers` cgroup (fail-safe)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    cg = target if target is not None else ensure_worker_cgroup(proc_cgroup=proc_cgroup, root=root)
    if cg is None:
        return False
    procs = cg / "cgroup.procs"
    if not procs.exists():
        return False
    try:
        rel_target = "/" + str(cg.resolve().relative_to(root.resolve())).lstrip("/")
        pid_cg_path = Path(f"/proc/{pid}/cgroup")
        if pid_cg_path.exists():
            for line in pid_cg_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("0::") and line[3:].rstrip("/") == rel_target.rstrip("/"):
                    return True
    except (OSError, ValueError):
        pass
    try:
        fd = os.open(str(procs), os.O_WRONLY)
        try:
            os.write(fd, str(pid).encode("ascii"))
        finally:
            os.close(fd)
        return True
    except OSError as exc:
        logger.warning("cannot move pid %s to worker cgroup %s: %s", pid, cg, exc)
        return False


def acp_worker_process_options(
    *,
    target: Path | None = None,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
) -> dict:
    """Return subprocess `preexec_fn` placing in-process ACP children into `agents/workers`."""
    cg = target if target is not None else ensure_worker_cgroup(proc_cgroup=proc_cgroup, root=root)
    if cg is None:
        return {}
    procs_path = str(cg / "cgroup.procs")
    oom_path = str(OOM_SCORE_ADJ_PATH)
    oom_bytes = str(AGENT_OOM_SCORE_ADJ).encode("ascii")

    def _preexec() -> None:
        for path, payload in ((oom_path, oom_bytes), (procs_path, str(os.getpid()).encode("ascii"))):
            try:
                fd = os.open(path, os.O_WRONLY)
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
            except OSError:
                pass

    return {"preexec_fn": _preexec}


def agent_process_options(orchestrator: bool = False) -> dict:
    # Orchestrators stay beside the API: they are part of the service the agent limits protect.
    if orchestrator:
        return {}
    cgroup = os.environ.get("ORCHESTRA_AGENT_CGROUP", "")
    if not cgroup and os.environ.get("ORCHESTRA_AGENT_CGROUP_REQUIRED") == "1":
        raise RuntimeError("delegated agent cgroup is unavailable; refusing to launch provider process")
    return {"preexec_fn": _move_subprocess_before_exec}
