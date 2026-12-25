"""Delegated cgroup v2 leaf management with process-group fallback."""
from __future__ import annotations
import asyncio, logging, os, signal
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
logger = logging.getLogger(__name__)
DEFAULT_AGENT_OOM_SCORE_ADJ, DEFAULT_ORCHESTRATOR_OOM_SCORE_ADJ = 1000, 800
_LEAF_ALIASES = {"orchestrators": "orchestrators", "workers": "agents/workers", "agents/workers": "agents/workers", "jobs": "agents/jobs", "agents/jobs": "agents/jobs"}
def normalize_leaf(leaf: str) -> str:
    norm = _LEAF_ALIASES.get((leaf or "").strip())
    if not norm:
        raise ValueError(f"unsupported cgroup leaf: {leaf!r}")
    return norm
@dataclass(frozen=True)
class ProcessPlacement:
    leaf: str; cgroup_path: Path | None; oom_score_adj: int
    def summary(self):
        return {"cgroup_leaf": self.leaf, "cgroup_path": str(self.cgroup_path) if self.cgroup_path else None}
class CgroupManager:
    """Manages delegated cgroup v2 leaves with graceful process-group fallback."""
    def __init__(self, service_cgroup: Path | None = None, *, proc_cgroup_path: Path = Path("/proc/self/cgroup"), cgroup_fs_root: Path = Path("/sys/fs/cgroup")) -> None:
        self._explicit_root, self._proc_cgroup_path, self._cgroup_fs_root = service_cgroup, proc_cgroup_path, cgroup_fs_root
        self.service_cgroup, self.enabled = None, False
    def _detect_service_cgroup(self) -> Path | None:
        if self._explicit_root is not None:
            return self._explicit_root
        if env_root := os.environ.get("ORCHESTRA_RUNNER_CGROUP_ROOT", "").strip():
            return Path(env_root)
        with suppress(OSError):
            for line in self._proc_cgroup_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("0::"):
                    cur = self._cgroup_fs_root / line[3:].lstrip("/")
                    return next((c for c in (cur, *cur.parents) if c.name == "orchestra-runner.service"), None)
        return None
    def setup(self) -> bool:
        root = self._detect_service_cgroup()
        if root is None or not root.exists():
            self.enabled = False
            return False
        try:
            self._enable_controllers(root)
            for rel in ("orchestrators", "agents", "agents/workers", "agents/jobs"):
                (root / rel).mkdir(parents=True, exist_ok=True)
            self._enable_controllers(root / "agents")
            probe = root / "agents" / "workers" / f".probe-{os.getpid()}"
            probe.mkdir(exist_ok=True); probe.rmdir()
        except OSError as exc:
            logger.info("cgroup v2 delegation unavailable (%s); using process groups", exc)
            self.enabled, self.service_cgroup = False, None
            return False
        self.service_cgroup, self.enabled = root, True
        return True
    @staticmethod
    def _enable_controllers(group: Path) -> None:
        ctrl, sub = group / "cgroup.controllers", group / "cgroup.subtree_control"
        if ctrl.exists() and sub.exists():
            want = ({"cpu", "io", "memory"} & set(ctrl.read_text().split())) - set(sub.read_text().split())
            if want:
                with suppress(OSError):
                    sub.write_text(" ".join(f"+{c}" for c in sorted(want)))
    def allocate_process_group(self, leaf: str, group_name: str, limits: dict[str, Any] | None = None) -> ProcessPlacement:
        norm = normalize_leaf(leaf)
        oom = DEFAULT_ORCHESTRATOR_OOM_SCORE_ADJ if norm == "orchestrators" else DEFAULT_AGENT_OOM_SCORE_ADJ
        if isinstance(limits, dict) and limits.get("oom_score_adj") is not None:
            oom = max(-1000, min(1000, int(limits["oom_score_adj"])))
        if not self.enabled or self.service_cgroup is None:
            return ProcessPlacement(norm, None, oom)
        group_dir = self.service_cgroup / norm / group_name
        try:
            group_dir.mkdir(parents=True, exist_ok=True)
            if isinstance(limits, dict):
                for key, fname in (("memory_high", "memory.high"), ("memory_max", "memory.max"), ("cpu_weight", "cpu.weight")):
                    if limits.get(key) is not None and (group_dir / fname).exists():
                        with suppress(OSError):
                            (group_dir / fname).write_text(str(limits[key]))
            return ProcessPlacement(norm, group_dir, oom)
        except OSError as exc:
            logger.warning("cgroup alloc failed for %s (%s); fallback to pgroup", group_name, exc)
            return ProcessPlacement(norm, None, oom)
    @staticmethod
    def make_preexec_fn(placement: ProcessPlacement) -> Callable[[], None]:
        cg_procs = str(placement.cgroup_path / "cgroup.procs") if placement.cgroup_path else None
        oom_val = str(placement.oom_score_adj).encode("ascii")
        def _preexec() -> None:
            for path, payload, strict in (("/proc/self/oom_score_adj", oom_val, False), (cg_procs, str(os.getpid()).encode("ascii"), True)):
                if path is None:
                    continue
                try:
                    fd = os.open(path, os.O_WRONLY)
                    try:
                        os.write(fd, payload)
                    finally:
                        os.close(fd)
                except OSError:
                    if strict:
                        raise
        return _preexec
    @staticmethod
    def kill_group(placement: ProcessPlacement, pid: int, sig: int) -> None:
        cg = placement.cgroup_path
        if cg is not None and cg.exists():
            if sig == signal.SIGKILL and (cg / "cgroup.kill").exists():
                with suppress(OSError):
                    (cg / "cgroup.kill").write_text("1")
            elif (cg / "cgroup.procs").exists():
                with suppress(OSError):
                    for raw_pid in (cg / "cgroup.procs").read_text().split():
                        with suppress(ValueError, OSError):
                            os.kill(int(raw_pid), sig)
        if pid > 0:
            with suppress(ProcessLookupError):
                try:
                    os.killpg(pid, sig)
                except PermissionError:
                    os.kill(pid, sig)
    @staticmethod
    async def terminate_and_reap(placement: ProcessPlacement, proc: asyncio.subprocess.Process, pid: int, sig: int, grace_s: float, wait_task: asyncio.Task[None] | None) -> None:
        CgroupManager.kill_group(placement, pid, sig)
        if sig != signal.SIGKILL and grace_s > 0:
            try:
                await asyncio.wait_for(proc.wait(), timeout=float(grace_s))
            except asyncio.TimeoutError:
                CgroupManager.kill_group(placement, pid, signal.SIGKILL)
        if wait_task is not None:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(wait_task), timeout=5.0)
    async def stop_children(self, children):
        for child in children:
            if child.state == "running":
                self.kill_group(child.placement, child.pid, signal.SIGKILL)
        waits = (c.wait_task if c.wait_task and not c.wait_task.cancelling() else c.process.wait() for c in children)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*waits, return_exceptions=True), timeout=5.0)
    @staticmethod
    def cleanup_group(placement: ProcessPlacement) -> None:
        if placement.cgroup_path is None:
            return
        with suppress(OSError):
            for child in sorted(placement.cgroup_path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if child.is_dir():
                    child.rmdir()
            placement.cgroup_path.rmdir()
