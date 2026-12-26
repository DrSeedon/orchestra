"""Delegated cgroup v2 leaf management with process-group fallback."""
from __future__ import annotations
import asyncio, logging, os, re, signal
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
logger = logging.getLogger(__name__)
DEFAULT_AGENT_OOM_SCORE_ADJ, DEFAULT_ORCHESTRATOR_OOM_SCORE_ADJ, DEFAULT_AGENT_NICE = 1000, 800, 10
DEFAULT_DAEMON_MEMORY_MIN, DEFAULT_DAEMON_MEMORY_SWAP_MAX, DEFAULT_DAEMON_CPU_WEIGHT = "128M", "0", "400"
DEFAULT_ORCHESTRATORS_CPU_WEIGHT, DEFAULT_AGENTS_CPU_WEIGHT = "200", "50"
DEFAULT_AGENTS_IO_SPEC = "rbps=125829120 wbps=62914560 riops=1500 wiops=800"
_LEAF_ALIASES = {"orchestrators": "orchestrators", "workers": "agents/workers", "agents/workers": "agents/workers", "jobs": "agents/jobs", "agents/jobs": "agents/jobs"}
_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
_SIZE_RE, _MAJ_MIN_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT])?B?$", re.I), re.compile(r"^\d+:\d+$")
def normalize_leaf(leaf: str) -> str:
    if not (norm := _LEAF_ALIASES.get((leaf or "").strip())): raise ValueError(f"unsupported cgroup leaf: {leaf!r}")
    return norm
def parse_cgroup_bytes(raw: str | int | None) -> str | None:
    if raw is None or not (val := str(raw).strip()) or val.lower() in ("none", "off", "unset"): return None
    if val.lower() in ("max", "infinity"): return "max"
    if not (m := _SIZE_RE.fullmatch(val)): raise ValueError(f"invalid cgroup byte limit: {raw!r}")
    return str(int(float(m.group(1)) * _SIZE_UNITS[(m.group(2) or "").upper()]))
def parse_agent_nice(raw: Any = None, default: int = DEFAULT_AGENT_NICE) -> int:
    src = os.environ.get("ORCHESTRA_RUNNER_AGENTS_NICE") if raw is None else raw
    try: return max(0, min(19, int(str(src).strip())))
    except (TypeError, ValueError, AttributeError): return max(0, min(19, int(default)))
def resolve_block_device(path: Path | str | None = None, *, sys_dev_block: Path = Path("/sys/dev/block"), dev_override: tuple[int, int] | None = None) -> str | None:
    """Resolve whole-disk MAJOR:MINOR for cgroup v2 `io.max` (maps partitions like sda1 -> sda)."""
    if dev_override is None:
        target = Path(path) if path is not None else Path(os.environ.get("ORCHESTRA_RUNNER_STATE_DIR") or "/")
        if not target.exists(): target = Path("/")
        try:
            st = os.stat(target).st_dev; maj, min_ = os.major(st), os.minor(st)
            if maj == 0 and target != Path("/"): st = os.stat("/").st_dev; maj, min_ = os.major(st), os.minor(st)
        except OSError: return None
    else: maj, min_ = dev_override
    if maj <= 0: return None
    entry = sys_dev_block / f"{maj}:{min_}"
    if (entry / "partition").exists():
        with suppress(OSError):
            if _MAJ_MIN_RE.fullmatch(parent_dev := (entry.resolve().parent / "dev").read_text(encoding="utf-8").strip()): return parent_dev
    with suppress(OSError):
        if (entry / "dev").exists() and _MAJ_MIN_RE.fullmatch(val := (entry / "dev").read_text(encoding="utf-8").strip()): return val
    return f"{maj}:{min_}"
def format_agents_io_max(*, path: Path | str | None = None, sys_dev_block: Path = Path("/sys/dev/block"), dev_override: tuple[int, int] | None = None, env: Mapping[str, str] | None = None) -> str | None:
    """Build opt-in `agents/io.max` rule; disabled (None) unless explicitly configured via env."""
    cfg = os.environ if env is None else env
    raw = (cfg.get("ORCHESTRA_RUNNER_AGENTS_IO_MAX") or "").strip()
    parts = [f"{k}={v}" for k, ek in (("rbps", "ORCHESTRA_RUNNER_AGENTS_IO_RBPS"), ("wbps", "ORCHESTRA_RUNNER_AGENTS_IO_WBPS"), ("riops", "ORCHESTRA_RUNNER_AGENTS_IO_RIOPS"), ("wiops", "ORCHESTRA_RUNNER_AGENTS_IO_WIOPS")) if (v := (cfg.get(ek) or "").strip())]
    if not parts and (not raw or raw.lower() in ("0", "false", "no", "off", "none")): return None
    if raw and _MAJ_MIN_RE.match(raw.split()[0]) and len(raw.split()) >= 2: return raw
    spec = " ".join(parts) if parts else (DEFAULT_AGENTS_IO_SPEC if raw.lower() in ("1", "true", "yes", "on", "default") else raw)
    dev = (cfg.get("ORCHESTRA_RUNNER_AGENTS_IO_DEV") or "").strip() or resolve_block_device(path, sys_dev_block=sys_dev_block, dev_override=dev_override)
    return f"{dev} {spec}" if dev and spec else None
@dataclass(frozen=True)
class ProcessPlacement:
    leaf: str; cgroup_path: Path | None; oom_score_adj: int; nice: int | None = None
    def summary(self): return {"cgroup_leaf": self.leaf, "cgroup_path": str(self.cgroup_path) if self.cgroup_path else None}
class CgroupManager:
    """Manages delegated cgroup v2 leaves with graceful process-group fallback."""
    def __init__(self, service_cgroup: Path | None = None, *, proc_cgroup_path: Path = Path("/proc/self/cgroup"), cgroup_fs_root: Path = Path("/sys/fs/cgroup"), sys_dev_block: Path = Path("/sys/dev/block")) -> None:
        self._explicit_root, self._proc_cgroup_path, self._cgroup_fs_root, self._sys_dev_block = service_cgroup, proc_cgroup_path, cgroup_fs_root, sys_dev_block
        self.service_cgroup, self.enabled = None, False
    def _detect_service_cgroup(self) -> Path | None:
        if self._explicit_root is not None: return self._explicit_root
        if env_root := os.environ.get("ORCHESTRA_RUNNER_CGROUP_ROOT", "").strip(): return Path(env_root)
        with suppress(OSError):
            for line in self._proc_cgroup_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("0::"):
                    cur = self._cgroup_fs_root / line[3:].lstrip("/")
                    return next((c for c in (cur, *cur.parents) if c.name == "orchestra-runner.service"), None)
        return None
    def setup(self) -> bool:
        root = self._detect_service_cgroup()
        if root is None or not root.exists(): self.enabled = False; return False
        try:
            self._enable_controllers(root)
            for rel in ("orchestrators", "agents", "agents/workers", "agents/jobs"): (root / rel).mkdir(parents=True, exist_ok=True)
            self._enable_controllers(root / "agents")
            probe = root / "agents" / "workers" / f".probe-{os.getpid()}"; probe.mkdir(exist_ok=True); probe.rmdir()
        except OSError as exc:
            logger.info("cgroup v2 delegation unavailable (%s); using process groups", exc)
            self.enabled, self.service_cgroup = False, None; return False
        self.service_cgroup, self.enabled = root, True
        self._apply_subgroup_policies(root)
        return True
    @staticmethod
    def _enable_controllers(group: Path) -> None:
        ctrl, sub = group / "cgroup.controllers", group / "cgroup.subtree_control"
        if ctrl.exists() and sub.exists() and (want := ({"cpu", "io", "memory"} & set(ctrl.read_text().split())) - set(sub.read_text().split())):
            with suppress(OSError): sub.write_text(" ".join(f"+{c}" for c in sorted(want)))
    @staticmethod
    def _write_cg_file(path: Path, value: str, *, label: str) -> bool:
        if not path.exists(): return False
        try:
            if path.read_text(encoding="utf-8").strip() != value: path.write_text(value, encoding="utf-8")
            return True
        except OSError as exc:
            logger.warning("cgroup %s write failed (%s=%s): %s", label, path, value, exc); return False
    def _apply_subgroup_policies(self, root: Path) -> None:
        env = os.environ
        if (runner := root / "runner").is_dir():
            for fname, ek, default, is_b in (("memory.min", "ORCHESTRA_RUNNER_DAEMON_MEMORY_MIN", DEFAULT_DAEMON_MEMORY_MIN, True), ("memory.swap.max", "ORCHESTRA_RUNNER_DAEMON_MEMORY_SWAP_MAX", DEFAULT_DAEMON_MEMORY_SWAP_MAX, True), ("cpu.weight", "ORCHESTRA_RUNNER_DAEMON_CPU_WEIGHT", DEFAULT_DAEMON_CPU_WEIGHT, False)):
                raw = env.get(ek, default)
                try: val = parse_cgroup_bytes(raw) if is_b else (raw.strip() or None)
                except ValueError as exc: logger.warning("invalid %s=%r: %s", ek, raw, exc); continue
                if val is not None: self._write_cg_file(runner / fname, val, label=f"runner/{fname}")
        if orch_w := env.get("ORCHESTRA_RUNNER_ORCHESTRATORS_CPU_WEIGHT", DEFAULT_ORCHESTRATORS_CPU_WEIGHT).strip():
            self._write_cg_file(root / "orchestrators" / "cpu.weight", orch_w, label="orchestrators/cpu.weight")
        agents = root / "agents"
        if ag_w := env.get("ORCHESTRA_RUNNER_AGENTS_CPU_WEIGHT", DEFAULT_AGENTS_CPU_WEIGHT).strip():
            self._write_cg_file(agents / "cpu.weight", ag_w, label="agents/cpu.weight")
        for fname, ek in (("memory.high", "ORCHESTRA_RUNNER_AGENTS_MEMORY_HIGH"), ("memory.max", "ORCHESTRA_RUNNER_AGENTS_MEMORY_MAX"), ("memory.swap.max", "ORCHESTRA_RUNNER_AGENTS_MEMORY_SWAP_MAX")):
            if raw := env.get(ek, "").strip():
                try:
                    if (val := parse_cgroup_bytes(raw)) is not None: self._write_cg_file(agents / fname, val, label=f"agents/{fname}")
                except ValueError as exc: logger.warning("invalid %s=%r: %s", ek, raw, exc)
        if io_line := format_agents_io_max(sys_dev_block=self._sys_dev_block, env=env):
            ctrl_file = agents / "cgroup.controllers" if (agents / "cgroup.controllers").exists() else root / "cgroup.controllers"
            if not (ctrl_file.exists() and "io" in ctrl_file.read_text(encoding="utf-8").split()) or not (agents / "io.max").exists():
                logger.warning("cgroup io controller unavailable; skipping agents/io.max (%s)", io_line)
            else: self._write_cg_file(agents / "io.max", io_line, label="agents/io.max")
    def allocate_process_group(self, leaf: str, group_name: str, limits: dict[str, Any] | None = None) -> ProcessPlacement:
        norm = normalize_leaf(leaf)
        oom = DEFAULT_ORCHESTRATOR_OOM_SCORE_ADJ if norm == "orchestrators" else DEFAULT_AGENT_OOM_SCORE_ADJ
        nice = parse_agent_nice() if norm.startswith("agents/") else None
        if isinstance(limits, dict):
            if limits.get("oom_score_adj") is not None: oom = max(-1000, min(1000, int(limits["oom_score_adj"])))
            if limits.get("nice") is not None: nice = parse_agent_nice(limits["nice"])
        if not self.enabled or self.service_cgroup is None: return ProcessPlacement(norm, None, oom, nice)
        group_dir = self.service_cgroup / norm / group_name
        try:
            group_dir.mkdir(parents=True, exist_ok=True)
            if isinstance(limits, dict):
                for key, fname in (("memory_high", "memory.high"), ("memory_max", "memory.max"), ("memory_swap_max", "memory.swap.max"), ("cpu_weight", "cpu.weight")):
                    if limits.get(key) is not None and (group_dir / fname).exists():
                        with suppress(OSError): (group_dir / fname).write_text(str(limits[key]))
            return ProcessPlacement(norm, group_dir, oom, nice)
        except OSError as exc:
            logger.warning("cgroup alloc failed for %s (%s); fallback to pgroup", group_name, exc)
            return ProcessPlacement(norm, None, oom, nice)
    @staticmethod
    def make_preexec_fn(placement: ProcessPlacement) -> Callable[[], None]:
        cg_procs = str(placement.cgroup_path / "cgroup.procs") if placement.cgroup_path else None
        oom_val, target_nice = str(placement.oom_score_adj).encode("ascii"), placement.nice
        def _preexec() -> None:
            if target_nice is not None:
                with suppress(OSError):
                    if (delta := target_nice - os.nice(0)) > 0: os.nice(delta)
            for path, payload, strict in (("/proc/self/oom_score_adj", oom_val, False), (cg_procs, str(os.getpid()).encode("ascii"), True)):
                if path is None: continue
                try:
                    fd = os.open(path, os.O_WRONLY)
                    try: os.write(fd, payload)
                    finally: os.close(fd)
                except OSError:
                    if strict: raise
        return _preexec
    @staticmethod
    def kill_group(placement: ProcessPlacement, pid: int, sig: int) -> None:
        cg = placement.cgroup_path
        if cg is not None and cg.exists():
            if sig == signal.SIGKILL and (cg / "cgroup.kill").exists():
                with suppress(OSError): (cg / "cgroup.kill").write_text("1")
            elif (cg / "cgroup.procs").exists():
                with suppress(OSError):
                    for raw_pid in (cg / "cgroup.procs").read_text().split():
                        with suppress(ValueError, OSError): os.kill(int(raw_pid), sig)
        if pid > 0:
            with suppress(ProcessLookupError):
                try: os.killpg(pid, sig)
                except PermissionError: os.kill(pid, sig)
    @staticmethod
    async def terminate_and_reap(placement: ProcessPlacement, proc: asyncio.subprocess.Process, pid: int, sig: int, grace_s: float, wait_task: asyncio.Task[None] | None) -> None:
        CgroupManager.kill_group(placement, pid, sig)
        if sig != signal.SIGKILL and grace_s > 0:
            try: await asyncio.wait_for(proc.wait(), timeout=float(grace_s))
            except asyncio.TimeoutError: CgroupManager.kill_group(placement, pid, signal.SIGKILL)
        if wait_task is not None:
            with suppress(asyncio.TimeoutError): await asyncio.wait_for(asyncio.shield(wait_task), timeout=5.0)
    async def stop_children(self, children):
        for child in children:
            if child.state == "running": self.kill_group(child.placement, child.pid, signal.SIGKILL)
        waits = (c.wait_task if c.wait_task and not c.wait_task.cancelling() else c.process.wait() for c in children)
        with suppress(asyncio.TimeoutError): await asyncio.wait_for(asyncio.gather(*waits, return_exceptions=True), timeout=5.0)
    @staticmethod
    def cleanup_group(placement: ProcessPlacement) -> None:
        if placement.cgroup_path is None: return
        with suppress(OSError):
            for child in sorted(placement.cgroup_path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if child.is_dir(): child.rmdir()
            placement.cgroup_path.rmdir()
