"""Background run job manager (V-919 compatible stdout_path + atomic rc_path)."""
from __future__ import annotations

import asyncio, json, logging, signal, time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cgroups import CgroupManager, ProcessPlacement
from .procs import merge_env, parse_signal, process_start_ticks
from .protocol import ERR_CONFLICT, ERR_INVALID_PARAMS, ERR_SPAWN_FAILED, ERR_UNKNOWN_JOB, RpcError, sha256_hex, validate_id
from .spool import SpoolStore, atomic_write_bytes

logger = logging.getLogger(__name__)


@dataclass
class ManagedBgJob:
    job_id: str; stdout_path: Path; rc_path: Path; placement: ProcessPlacement
    process: asyncio.subprocess.Process; pid: int; start_ticks: str
    timeout_s: float | None = None; started_at: float = field(default_factory=time.time)
    exited_at: float | None = None; exit_code: int | None = None; state: str = "running"
    wait_task: asyncio.Task[None] | None = None; timeout_task: asyncio.Task[None] | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id, "state": self.state, "pid": self.pid, "start_ticks": self.start_ticks,
            "exit_code": self.exit_code, "stdout_path": str(self.stdout_path), "rc_path": str(self.rc_path),
            "cgroup_leaf": self.placement.leaf,
            "cgroup_path": str(self.placement.cgroup_path) if self.placement.cgroup_path else None,
            "started_at": self.started_at, "exited_at": self.exited_at,
        }


class BgJobManager:
    """Spawns and monitors background run jobs in the agents/jobs cgroup leaf."""

    def __init__(self, instance_id: str, spool_store: SpoolStore, cgroups: CgroupManager) -> None:
        self.instance_id, self.spool_store, self.cgroups = instance_id, spool_store, cgroups
        self._jobs: dict[str, ManagedBgJob] = {}; self._fp: dict[str, str] = {}

    def _save(self, job_id: str, **fields: Any) -> None:
        self.spool_store.save_reservation("bg", job_id, {"job_id": job_id, "instance_id": self.instance_id, **fields})

    async def spawn(self, *, job_id: str, cmd: list[str] | str, cwd: str | None = None, env: dict[str, str] | None = None, stdout_path: str, rc_path: str, timeout_s: float | None = None) -> dict[str, Any]:
        job_id = validate_id("job_id", job_id)
        if isinstance(cmd, str) and cmd.strip():
            argv = ["/bin/sh", "-c", cmd]
        elif isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
            argv = list(cmd)
        else:
            raise RpcError(ERR_INVALID_PARAMS, "cmd must be a non-empty string or list of strings")
        if not isinstance(stdout_path, str) or not stdout_path or not isinstance(rc_path, str) or not rc_path:
            raise RpcError(ERR_INVALID_PARAMS, "stdout_path and rc_path are required")
        fp = sha256_hex(json.dumps({"argv": argv, "cwd": cwd, "out": stdout_path, "rc": rc_path}, sort_keys=True).encode())
        if job_id in self._jobs:
            if self._fp.get(job_id) != fp:
                raise RpcError(ERR_CONFLICT, f"job_id {job_id!r} already reserved with different params")
            return {**self._jobs[job_id].summary(), "idempotent": True}
        out_p, rc_p = Path(stdout_path), Path(rc_path)
        out_p.parent.mkdir(parents=True, exist_ok=True); rc_p.parent.mkdir(parents=True, exist_ok=True); rc_p.unlink(missing_ok=True)
        placement = self.cgroups.allocate_process_group("agents/jobs", f"bg-{job_id}")
        self._save(job_id, status="reserved", stdout_path=stdout_path, rc_path=rc_path, fingerprint=fp)
        try:
            with open(out_p, "wb") as out_fh:
                sub = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.DEVNULL, stdout=out_fh, stderr=asyncio.subprocess.STDOUT,
                    cwd=cwd, env=merge_env(env), start_new_session=True, preexec_fn=self.cgroups.make_preexec_fn(placement),
                )
        except OSError as exc:
            self.cgroups.cleanup_group(placement); self._save(job_id, status="failed", error=str(exc))
            raise RpcError(ERR_SPAWN_FAILED, f"bg spawn failed: {exc}") from exc
        job = ManagedBgJob(job_id, out_p, rc_p, placement, sub, sub.pid, process_start_ticks(sub.pid), float(timeout_s) if timeout_s is not None else None)
        self._jobs[job_id], self._fp[job_id] = job, fp
        self._save(job_id, status="running", pid=job.pid, start_ticks=job.start_ticks, stdout_path=stdout_path, rc_path=rc_path)
        job.wait_task = asyncio.create_task(self._wait_job(job))
        if job.timeout_s is not None and job.timeout_s > 0:
            job.timeout_task = asyncio.create_task(self._enforce_timeout(job))
        return {**job.summary(), "idempotent": False}

    def status(self, *, job_id: str) -> dict[str, Any]:
        if (job := self._jobs.get(validate_id("job_id", job_id))) is None:
            raise RpcError(ERR_UNKNOWN_JOB, f"unknown job_id: {job_id}")
        return job.summary()

    async def kill(self, *, job_id: str, sig: str | int = "SIGTERM", grace_s: float = 5.0) -> dict[str, Any]:
        if (job := self._jobs.get(validate_id("job_id", job_id))) is None:
            raise RpcError(ERR_UNKNOWN_JOB, f"unknown job_id: {job_id}")
        signum = parse_signal(sig)
        if job.state == "running":
            job.state = "killed"
            await self.cgroups.terminate_and_reap(job.placement, job.process, job.pid, signum, grace_s, job.wait_task)
        return job.summary()

    def list_jobs(self) -> list[dict[str, Any]]:
        return [j.summary() for j in self._jobs.values()]

    async def _wait_job(self, job: ManagedBgJob) -> None:
        rc = await job.process.wait()
        if job.timeout_task is not None and not job.timeout_task.done():
            job.timeout_task.cancel()
        job.exit_code, job.exited_at = rc, time.time()
        if job.state == "running":
            job.state = "exited"
        try:
            atomic_write_bytes(job.rc_path, f"{rc}\n".encode("ascii"), tmp_name=f"{job.rc_path.name}.tmp", dir_mode=0o755)
        except OSError as exc:
            logger.error("bg job %s failed to write rc_path %s: %s", job.job_id, job.rc_path, exc)
        self.cgroups.cleanup_group(job.placement)
        self._save(job.job_id, status=job.state, pid=job.pid, exit_code=rc, stdout_path=str(job.stdout_path), rc_path=str(job.rc_path))

    async def _enforce_timeout(self, job: ManagedBgJob) -> None:
        with suppress(asyncio.CancelledError):
            assert job.timeout_s is not None
            await asyncio.sleep(job.timeout_s)
            if job.state == "running":
                job.state = "timed_out"
                await self.cgroups.terminate_and_reap(job.placement, job.process, job.pid, signal.SIGTERM, 2.0, None)

    async def shutdown(self, *, kill_children: bool = True) -> None:
        for job in self._jobs.values():
            if job.timeout_task is not None and not job.timeout_task.done():
                job.timeout_task.cancel()
        if kill_children:
            for job in list(self._jobs.values()):
                if job.state == "running":
                    self.cgroups.kill_group(job.placement, job.pid, signal.SIGKILL)
            if tasks := [j.wait_task for j in self._jobs.values() if j.wait_task is not None]:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
