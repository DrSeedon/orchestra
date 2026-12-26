"""Place external agent commands in the delegated, resource-limited cgroup."""

from __future__ import annotations

import os
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping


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
DEFAULT_API_MEMORY_MIN = "1G"
DEFAULT_API_MEMORY_LOW = "3G"
DEFAULT_API_MEMORY_SWAP_MAX = "0"
DEFAULT_API_CPU_WEIGHT = "400"
DEFAULT_AGENTS_CPU_WEIGHT = "50"
CONTROLLER_SWAP_GATE_MIB = 512.0
# Heavy non-controller process patterns that must be evacuated from `orchestra-api`
# before tightening `orchestra-api/memory.swap.max`.
HEAVY_PROCESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bantigravity\b", re.IGNORECASE),
    re.compile(r"\b1cv8\b", re.IGNORECASE),
    re.compile(r"\b(?:chromium|chrome|playwright)\b", re.IGNORECASE),
    re.compile(r"\bmcp_stdio\.py\b", re.IGNORECASE),
    re.compile(r"\b(?:codex|claude|grok)\b", re.IGNORECASE),
)
_CGROUP_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
_CGROUP_SIZE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT])?B?$", re.IGNORECASE)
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


def _parse_cgroup_bytes(raw: str | int | None) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    if not val or val.lower() in {"none", "off", "unset"}:
        return None
    if val.lower() in {"max", "infinity"}:
        return "max"
    match = _CGROUP_SIZE_RE.fullmatch(val)
    if match is None:
        raise ValueError(f"invalid cgroup byte limit: {raw!r}")
    return str(int(float(match.group(1)) * _CGROUP_SIZE_UNITS[(match.group(2) or "").upper()]))


def _parse_cpu_weight(raw: str | int | None) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    weight = int(val)
    if not 1 <= weight <= 10000:
        raise ValueError(f"cpu.weight out of range [1, 10000]: {weight}")
    return str(weight)


def _is_controller_uvicorn_proc(pid: int, cmdline: str, main_pid: int | None) -> bool:
    if main_pid is not None and pid == main_pid:
        return True
    cmd = cmdline.lower()
    return "uvicorn" in cmd and "app.main:app" in cmd


def _is_heavy_non_controller_proc(comm: str, cmdline: str) -> bool:
    haystack = f"{comm} {cmdline}"
    return any(pat.search(haystack) for pat in HEAVY_PROCESS_PATTERNS)


def _check_controller_swap_gate(
    api_cg: Path,
    *,
    proc_root: Path = Path("/proc"),
    main_pid: int | None = None,
    swap_threshold_mib: float = CONTROLLER_SWAP_GATE_MIB,
) -> tuple[bool, list[str], float]:
    """Verify no heavy non-controller process or >threshold resident swap sits in `orchestra-api`.

    In Linux cgroup v2, live-migrating a process out of `orchestra-api` leaves its
    historical `memory.swap.current` charge behind (no-charge-migration). Only
    currently resident non-controller `VmSwap` is gated; excess cgroup charge is
    surfaced as informational `residual_migrated_swap_mib`.
    """
    procs_file = api_cg / "cgroup.procs"
    if not procs_file.exists():
        return True, [], 0.0
    try:
        raw_pids = procs_file.read_text(encoding="utf-8").split()
    except OSError as exc:
        return False, [f"cannot read {procs_file}: {exc}"], 0.0

    controller_swap_bytes = 0
    resident_non_ctrl_swap_bytes = 0
    heavy_pids: list[str] = []
    for token in raw_pids:
        if not token.isdigit():
            continue
        pid = int(token)
        pdir = proc_root / token
        if not pdir.is_dir():
            continue
        try:
            comm = (pdir / "comm").read_text(encoding="utf-8").strip()
        except OSError:
            comm = ""
        try:
            cmdline = (pdir / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        except OSError:
            cmdline = ""
        swap_kb = 0
        try:
            for line in (pdir / "status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmSwap:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        swap_kb = int(parts[1])
                    break
        except OSError:
            pass
        if _is_controller_uvicorn_proc(pid, cmdline, main_pid):
            controller_swap_bytes += swap_kb * 1024
            continue
        resident_non_ctrl_swap_bytes += swap_kb * 1024
        if _is_heavy_non_controller_proc(comm, cmdline):
            heavy_pids.append(f"{pid}:{comm or '?'}")

    resident_non_ctrl_swap_mib = resident_non_ctrl_swap_bytes / (1024.0 * 1024.0)
    residual_migrated_swap_mib = 0.0
    swap_cur_file = api_cg / "memory.swap.current"
    if swap_cur_file.exists():
        try:
            swap_cur_raw = swap_cur_file.read_text(encoding="utf-8").strip()
            if swap_cur_raw.isdigit():
                cg_swap_bytes = int(swap_cur_raw)
                residual_bytes = max(0, cg_swap_bytes - (controller_swap_bytes + resident_non_ctrl_swap_bytes))
                residual_migrated_swap_mib = residual_bytes / (1024.0 * 1024.0)
        except OSError:
            pass

    reasons: list[str] = []
    if heavy_pids:
        reasons.append(
            f"{len(heavy_pids)} heavy non-controller process(es) still reside in {api_cg.name} "
            f"({', '.join(heavy_pids[:5])})"
        )
    if resident_non_ctrl_swap_mib > swap_threshold_mib:
        reasons.append(
            f"resident non-controller swap in {api_cg.name} is {resident_non_ctrl_swap_mib:.1f} MiB "
            f"(exceeds {swap_threshold_mib:.1f} MiB gate)"
        )
    if residual_migrated_swap_mib > 0.0:
        logger.info(
            "%s has residual_migrated_swap_mib=%.1f MiB (historical unmigrated cgroup v2 swap charge; safe for memory.swap.max=0)",
            api_cg.name,
            residual_migrated_swap_mib,
        )
    return not reasons, reasons, residual_migrated_swap_mib


def _current_orchestra_api_service(
    *,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
) -> Path | None:
    try:
        lines = proc_cgroup.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            rel = line[3:].lstrip("/").rstrip("/")
            if not rel:
                return None
            current = root / rel
            if current.name == "orchestra-api" and current.parent.name == "orchestra.service":
                return current.parent
            return None
    return None


def _write_subgroup_knob(path: Path, value: str, *, label: str, applied: dict[str, str], errors: dict[str, str]) -> None:
    if not path.exists():
        return
    try:
        if path.read_text(encoding="utf-8").strip() != value:
            path.write_text(value, encoding="utf-8")
        applied[label] = value
    except OSError as exc:
        logger.warning("controller subgroup cgroup write failed (%s=%s): %s", label, value, exc)
        errors[label] = str(exc)


def apply_controller_subgroup_limits(
    *,
    service: Path | None = None,
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    root: Path = Path("/sys/fs/cgroup"),
    proc_root: Path = Path("/proc"),
    env: Mapping[str, str] | None = None,
    swap_threshold_mib: float = CONTROLLER_SWAP_GATE_MIB,
    main_pid: int | None = None,
) -> dict[str, Any]:
    """Apply fail-safe subgroup limits so `orchestra-api` is protected without swap-capping workers."""
    if service is None:
        service = _current_orchestra_api_service(proc_cgroup=proc_cgroup, root=root)
        if service is None:
            return {"applied": {}, "skipped": {"scope": "not running in orchestra.service/orchestra-api"}, "errors": {}}
    elif not service.is_dir():
        return {"applied": {}, "skipped": {"scope": f"cgroup not present: {service}"}, "errors": {}}

    cfg = os.environ if env is None else env
    applied: dict[str, str] = {}
    skipped: dict[str, str] = {}
    errors: dict[str, str] = {}
    residual_migrated_swap_mib = 0.0

    try:
        agents_cpu_weight = _parse_cpu_weight(cfg.get("ORCHESTRA_AGENTS_CPU_WEIGHT", DEFAULT_AGENTS_CPU_WEIGHT))
    except ValueError as exc:
        logger.warning("invalid ORCHESTRA_AGENTS_CPU_WEIGHT: %s", exc)
        agents_cpu_weight = DEFAULT_AGENTS_CPU_WEIGHT

    try:
        api_cpu_weight = _parse_cpu_weight(cfg.get("ORCHESTRA_API_CPU_WEIGHT", DEFAULT_API_CPU_WEIGHT))
    except ValueError as exc:
        logger.warning("invalid ORCHESTRA_API_CPU_WEIGHT: %s", exc)
        api_cpu_weight = DEFAULT_API_CPU_WEIGHT

    # 1. Keep `agents` and `agents/workers` completely un-capped on memory/swap and lower CPU priority.
    for rel, label_prefix in (("agents", "agents"), ("agents/workers", "agents/workers")):
        cg = service / rel
        if not cg.is_dir():
            continue
        _write_subgroup_knob(cg / "memory.min", "0", label=f"{label_prefix}/memory.min", applied=applied, errors=errors)
        _write_subgroup_knob(cg / "memory.low", "0", label=f"{label_prefix}/memory.low", applied=applied, errors=errors)
        _write_subgroup_knob(cg / "memory.swap.max", "max", label=f"{label_prefix}/memory.swap.max", applied=applied, errors=errors)
        if agents_cpu_weight is not None:
            _write_subgroup_knob(cg / "cpu.weight", agents_cpu_weight, label=f"{label_prefix}/cpu.weight", applied=applied, errors=errors)

    # 2. Protect `orchestra-api` positively; tighten `memory.swap.max` ONLY after pre-flight gate passes.
    api_cg = service / "orchestra-api"
    if api_cg.is_dir():
        for fname, env_key, default in (
            ("memory.min", "ORCHESTRA_API_MEMORY_MIN", DEFAULT_API_MEMORY_MIN),
            ("memory.low", "ORCHESTRA_API_MEMORY_LOW", DEFAULT_API_MEMORY_LOW),
        ):
            raw = cfg.get(env_key, default)
            try:
                val = _parse_cgroup_bytes(raw)
            except ValueError as exc:
                logger.warning("invalid %s=%r: %s", env_key, raw, exc)
                skipped[f"orchestra-api/{fname}"] = str(exc)
                continue
            if val is not None:
                _write_subgroup_knob(api_cg / fname, val, label=f"orchestra-api/{fname}", applied=applied, errors=errors)
        if api_cpu_weight is not None:
            _write_subgroup_knob(api_cg / "cpu.weight", api_cpu_weight, label="orchestra-api/cpu.weight", applied=applied, errors=errors)

        raw_swap = cfg.get("ORCHESTRA_API_MEMORY_SWAP_MAX", DEFAULT_API_MEMORY_SWAP_MAX)
        try:
            swap_val = _parse_cgroup_bytes(raw_swap)
        except ValueError as exc:
            logger.warning("invalid ORCHESTRA_API_MEMORY_SWAP_MAX=%r: %s", raw_swap, exc)
            skipped["orchestra-api/memory.swap.max"] = str(exc)
            swap_val = None
        if swap_val is not None:
            if swap_val == "max":
                _write_subgroup_knob(api_cg / "memory.swap.max", swap_val, label="orchestra-api/memory.swap.max", applied=applied, errors=errors)
            else:
                gate_ok, reasons, residual_migrated_swap_mib = _check_controller_swap_gate(
                    api_cg,
                    proc_root=proc_root,
                    main_pid=main_pid,
                    swap_threshold_mib=swap_threshold_mib,
                )
                if gate_ok:
                    _write_subgroup_knob(api_cg / "memory.swap.max", swap_val, label="orchestra-api/memory.swap.max", applied=applied, errors=errors)
                else:
                    reason = "; ".join(reasons)
                    logger.warning("skipping orchestra-api/memory.swap.max=%s: %s", swap_val, reason)
                    skipped["orchestra-api/memory.swap.max"] = reason

    return {
        "applied": applied,
        "skipped": skipped,
        "errors": errors,
        "residual_migrated_swap_mib": residual_migrated_swap_mib,
    }


def agent_process_options(orchestrator: bool = False) -> dict:
    # Orchestrators stay beside the API: they are part of the service the agent limits protect.
    if orchestrator:
        return {}
    cgroup = os.environ.get("ORCHESTRA_AGENT_CGROUP", "")
    if not cgroup and os.environ.get("ORCHESTRA_AGENT_CGROUP_REQUIRED") == "1":
        raise RuntimeError("delegated agent cgroup is unavailable; refusing to launch provider process")
    return {"preexec_fn": _move_subprocess_before_exec}
