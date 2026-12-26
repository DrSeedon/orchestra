#!/usr/bin/env python3
"""Staged rollout & read-only verifier for Orchestra controller/runner cgroup isolation.

Modes (mutually exclusive; default is `--dry-run`):
  --dry-run   Read-only pre-flight audit + exact installation plan (default).
  --verify    Read-only live cgroup, block-device `io.max`, and `VmSwap` report.
  --apply     Install systemd drop-in(s) and run `systemctl daemon-reload` ONLY
              after passing the `orchestra-api` pre-flight evacuation gate.

Safety guarantees:
  - NEVER modifies, reloads, or restarts `kesha-bot-vps.service` or
    `telegram-bot-api.service` (Priority #1 stays untouched).
  - NEVER restarts `orchestra.service`, `orchestra-runner.service`, or
    `agy-hub-mux.service`.
  - HARD REFUSAL to install `55-controller-protection.conf` or apply
    `orchestra-api/memory.swap.max=0` while any heavy non-controller process
    (e.g. `antigravity`, `1cv8`) or >512 MiB of non-controller swap remains
    inside `orchestra.service/orchestra-api`.
  - Parent `orchestra.service` keeps `MemorySwapMax=infinity` so
    `orchestra.service/agents/workers` is NEVER swap-capped.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.agent_cgroups import (
    CONTROLLER_SWAP_GATE_MIB,
    HEAVY_PROCESS_PATTERNS,
    _is_controller_uvicorn_proc,
    _is_heavy_non_controller_proc,
    apply_controller_subgroup_limits,
)
from app.runner.cgroups import DEFAULT_AGENTS_IO_SPEC, resolve_block_device

PROTECTED_UNITS = ("kesha-bot-vps.service", "telegram-bot-api.service")
CONTROLLER_DROPIN_NAME = "55-controller-protection.conf"
RUNNER_DROPIN_NAME = "55-runner-isolation.conf"
DEFAULT_SWAP_THRESHOLD_MIB = CONTROLLER_SWAP_GATE_MIB

_CGROUP_FIELDS = (
    "cgroup.controllers",
    "cgroup.subtree_control",
    "memory.min",
    "memory.low",
    "memory.high",
    "memory.max",
    "memory.swap.max",
    "memory.swap.current",
    "cpu.weight",
    "io.max",
)


@dataclass(frozen=True)
class ProcSnapshot:
    pid: int
    ppid: int
    comm: str
    rss_kb: int
    swap_kb: int
    nice: int | None
    oom_score_adj: int | None
    cmdline: str
    cgroup: str

    @property
    def swap_mib(self) -> float:
        return self.swap_kb / 1024.0

    @property
    def rss_mib(self) -> float:
        return self.rss_kb / 1024.0


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    cgroup_path: Path
    controller_pid: int | None
    total_procs: int
    non_controller_procs: tuple[ProcSnapshot, ...]
    heavy_offenders: tuple[ProcSnapshot, ...]
    non_controller_swap_mib: float
    cgroup_swap_current_mib: float | None
    threshold_mib: float
    reasons: tuple[str, ...]
    residual_migrated_swap_mib: float = 0.0


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _systemctl_main_pid(unit: str) -> int | None:
    try:
        res = subprocess.run(
            ["systemctl", "show", "-p", "MainPID", "--value", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            pid = int(res.stdout.strip())
            return pid if pid > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def inspect_proc(pid: int, *, proc_root: Path = Path("/proc")) -> ProcSnapshot | None:
    pdir = proc_root / str(pid)
    if not pdir.is_dir():
        return None
    comm = _read_text(pdir / "comm") or ""
    status = _read_text(pdir / "status") or ""
    rss_kb = swap_kb = ppid = 0
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                rss_kb = int(parts[1])
        elif line.startswith("VmSwap:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                swap_kb = int(parts[1])
        elif line.startswith("PPid:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                ppid = int(parts[1])
    nice: int | None = None
    if stat_txt := _read_text(pdir / "stat"):
        rest = stat_txt.rpartition(")")[2].split()
        if len(rest) > 16:
            try:
                nice = int(rest[16])
            except ValueError:
                pass
    oom_adj: int | None = None
    if oom_txt := _read_text(pdir / "oom_score_adj"):
        try:
            oom_adj = int(oom_txt)
        except ValueError:
            pass
    try:
        raw_cmd = (pdir / "cmdline").read_bytes()
        cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    except OSError:
        cmdline = ""
    cg_raw = _read_text(pdir / "cgroup") or ""
    cgroup = next((ln[3:] for ln in cg_raw.splitlines() if ln.startswith("0::")), cg_raw.replace("\n", " "))
    return ProcSnapshot(
        pid=pid,
        ppid=ppid,
        comm=comm,
        rss_kb=rss_kb,
        swap_kb=swap_kb,
        nice=nice,
        oom_score_adj=oom_adj,
        cmdline=cmdline,
        cgroup=cgroup,
    )


def _is_controller_uvicorn(proc: ProcSnapshot, main_pid: int | None) -> bool:
    return _is_controller_uvicorn_proc(proc.pid, proc.cmdline, main_pid)


def _is_heavy_non_controller(proc: ProcSnapshot) -> bool:
    return _is_heavy_non_controller_proc(proc.comm, proc.cmdline)


def check_orchestra_api_preflight(
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_root: Path = Path("/proc"),
    main_pid: int | None = None,
    swap_threshold_mib: float = DEFAULT_SWAP_THRESHOLD_MIB,
) -> PreflightResult:
    """Inspect `orchestra.service/orchestra-api` and refuse unsafe swap tightening."""
    service_cg = cgroup_root / "system.slice" / "orchestra.service"
    api_cg = service_cg / "orchestra-api"
    target_cg = api_cg if (api_cg / "cgroup.procs").exists() else service_cg
    procs_file = target_cg / "cgroup.procs"

    if not procs_file.exists():
        return PreflightResult(
            ok=True,
            cgroup_path=target_cg,
            controller_pid=main_pid,
            total_procs=0,
            non_controller_procs=(),
            heavy_offenders=(),
            non_controller_swap_mib=0.0,
            cgroup_swap_current_mib=None,
            threshold_mib=swap_threshold_mib,
            reasons=(),
        )

    if main_pid is None and proc_root == Path("/proc"):
        main_pid = _systemctl_main_pid("orchestra.service")

    raw_pids = (_read_text(procs_file) or "").split()
    snaps: list[ProcSnapshot] = []
    for token in raw_pids:
        if token.isdigit():
            snap = inspect_proc(int(token), proc_root=proc_root)
            if snap is not None:
                snaps.append(snap)

    controller_swap_bytes = 0
    non_controller: list[ProcSnapshot] = []
    heavy: list[ProcSnapshot] = []
    resolved_controller_pid = main_pid

    for snap in snaps:
        if _is_controller_uvicorn(snap, main_pid):
            resolved_controller_pid = snap.pid
            controller_swap_bytes += snap.swap_kb * 1024
            continue
        non_controller.append(snap)
        if _is_heavy_non_controller(snap):
            heavy.append(snap)

    non_controller.sort(key=lambda s: (s.swap_kb, s.rss_kb), reverse=True)
    heavy.sort(key=lambda s: (s.swap_kb, s.rss_kb), reverse=True)
    resident_non_ctrl_swap_bytes = sum(s.swap_kb for s in non_controller) * 1024
    resident_non_ctrl_swap_mib = resident_non_ctrl_swap_bytes / (1024.0 * 1024.0)

    cg_swap_bytes: int | None = None
    cg_swap_mib: float | None = None
    if swap_cur := _read_text(target_cg / "memory.swap.current"):
        if swap_cur.isdigit():
            cg_swap_bytes = int(swap_cur)
            cg_swap_mib = cg_swap_bytes / (1024.0 * 1024.0)

    # In Linux cgroup v2, live-migrating a process does not move its historical
    # `memory.swap.current` charge. Gate only currently resident non-controller
    # VmSwap and surface excess charge as informational residual_migrated_swap_mib.
    residual_migrated_swap_mib = 0.0
    if cg_swap_bytes is not None:
        residual_bytes = max(0, cg_swap_bytes - (controller_swap_bytes + resident_non_ctrl_swap_bytes))
        residual_migrated_swap_mib = residual_bytes / (1024.0 * 1024.0)

    reasons: list[str] = []
    if heavy:
        reasons.append(
            f"{len(heavy)} heavy non-controller process(es) still reside in {target_cg.name}"
        )
    if resident_non_ctrl_swap_mib > swap_threshold_mib:
        reasons.append(
            f"resident non-controller swap in {target_cg.name} is {resident_non_ctrl_swap_mib:.1f} MiB "
            f"(exceeds {swap_threshold_mib:.1f} MiB gate)"
        )

    return PreflightResult(
        ok=not reasons,
        cgroup_path=target_cg,
        controller_pid=resolved_controller_pid,
        total_procs=len(snaps),
        non_controller_procs=tuple(non_controller),
        heavy_offenders=tuple(heavy),
        non_controller_swap_mib=resident_non_ctrl_swap_mib,
        cgroup_swap_current_mib=cg_swap_mib,
        threshold_mib=swap_threshold_mib,
        reasons=tuple(reasons),
        residual_migrated_swap_mib=residual_migrated_swap_mib,
    )


def probe_io_max_support(
    *,
    path: Path | str = "/",
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    sys_dev_block: Path = Path("/sys/dev/block"),
) -> dict[str, object]:
    dev = resolve_block_device(path, sys_dev_block=sys_dev_block)
    runner_cg = cgroup_root / "system.slice" / "orchestra-runner.service"
    agents_cg = runner_cg / "agents"
    ctrl_path = agents_cg / "cgroup.controllers" if (agents_cg / "cgroup.controllers").exists() else runner_cg / "cgroup.controllers"
    controllers = (_read_text(ctrl_path) or "").split()
    io_controller = "io" in controllers
    io_max_file = agents_cg / "io.max" if (agents_cg / "io.max").exists() else runner_cg / "io.max"
    return {
        "device": dev,
        "io_controller": io_controller,
        "io_max_path": str(io_max_file) if io_max_file.exists() else None,
        "io_max_supported": bool(dev and io_controller and io_max_file.exists()),
        "opt_in_example": f"{dev} {DEFAULT_AGENTS_IO_SPEC}" if dev else None,
    }


def _print_preflight(res: PreflightResult) -> None:
    verdict = "PASS" if res.ok else "BLOCKED"
    print(f"Pre-flight gate ({res.cgroup_path}): {verdict}")
    print(
        f"  controller_pid={res.controller_pid} total_procs={res.total_procs} "
        f"non_controller_procs={len(res.non_controller_procs)} "
        f"non_controller_swap={res.non_controller_swap_mib:.1f} MiB "
        f"(gate <= {res.threshold_mib:.1f} MiB)"
    )
    if res.cgroup_swap_current_mib is not None:
        print(f"  cgroup memory.swap.current={res.cgroup_swap_current_mib:.1f} MiB")
    if res.residual_migrated_swap_mib > 0.0:
        print(
            f"  NOTE: residual_migrated_swap_mib={res.residual_migrated_swap_mib:.1f} MiB "
            "(historical unmigrated cgroup v2 swap charge; safe for orchestra-api/memory.swap.max=0)"
        )
    if res.reasons:
        for reason in res.reasons:
            print(f"  REFUSAL REASON: {reason}")
        shown = list(res.heavy_offenders[:15])
        if not shown:
            shown = list(res.non_controller_procs[:15])
        if shown:
            print("  Top offending processes inside orchestra-api:")
            for proc in shown:
                cmd = proc.cmdline[:100] if proc.cmdline else proc.comm
                print(
                    f"    PID={proc.pid:7d} PPID={proc.ppid:7d} COMM={proc.comm:15s} "
                    f"SWAP={proc.swap_mib:7.1f} MiB RSS={proc.rss_mib:7.1f} MiB CMD={cmd}"
                )
        print("  Required remediation before installing 55-controller-protection.conf:")
        print("    1. Evacuate Hub Gemini `antigravity acp` out of orchestra-api (enable agy-hub-mux.service or restart with worker-cgroup isolation).")
        print("    2. Relocate or stop stray non-controller processes (e.g. external daemons / 1cv8) from orchestra-api.")
        print("    3. Re-run `python3 scripts/apply_controller_isolation.py --dry-run` until gate reports PASS.")


def _print_cgroup_tree(label: str, cg_path: Path) -> None:
    if not cg_path.is_dir():
        print(f"[{label}] {cg_path}: (not present)")
        return
    print(f"[{label}] {cg_path}")
    for field in _CGROUP_FIELDS:
        val = _read_text(cg_path / field)
        if val is not None:
            display = val if val != "" else "(empty)"
            print(f"  {field:24s} = {display}")


def run_verify(
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_root: Path = Path("/proc"),
    sys_dev_block: Path = Path("/sys/dev/block"),
    main_pid: int | None = None,
    swap_threshold_mib: float = DEFAULT_SWAP_THRESHOLD_MIB,
) -> int:
    print("=== Controller & Runner Cgroup Isolation Verify (read-only) ===")
    io_info = probe_io_max_support(cgroup_root=cgroup_root, sys_dev_block=sys_dev_block)
    print(
        f"Block device: {io_info['device'] or '(unresolved)'} | "
        f"io_controller={io_info['io_controller']} | "
        f"io.max_supported={io_info['io_max_supported']} | "
        f"default_agents_io_max=disabled (opt-in example: {io_info['opt_in_example'] or 'n/a'})"
    )
    print("")
    groups = (
        ("kesha-bot-vps (Priority #1 — UNTOUCHED)", cgroup_root / "system.slice" / "kesha-bot-vps.service"),
        ("orchestra.service", cgroup_root / "system.slice" / "orchestra.service"),
        ("orchestra.service/orchestra-api", cgroup_root / "system.slice" / "orchestra.service" / "orchestra-api"),
        ("orchestra.service/agents", cgroup_root / "system.slice" / "orchestra.service" / "agents"),
        ("orchestra.service/agents/workers", cgroup_root / "system.slice" / "orchestra.service" / "agents" / "workers"),
        ("orchestra-runner.service", cgroup_root / "system.slice" / "orchestra-runner.service"),
        ("orchestra-runner.service/runner", cgroup_root / "system.slice" / "orchestra-runner.service" / "runner"),
        ("orchestra-runner.service/orchestrators", cgroup_root / "system.slice" / "orchestra-runner.service" / "orchestrators"),
        ("orchestra-runner.service/agents", cgroup_root / "system.slice" / "orchestra-runner.service" / "agents"),
    )
    for label, path in groups:
        _print_cgroup_tree(label, path)
    print("")
    print("=== Live Controller & Runner Process Metrics ===")
    for unit, override_pid in (("orchestra.service", main_pid), ("orchestra-runner.service", None)):
        pid = override_pid if override_pid is not None else (_systemctl_main_pid(unit) if proc_root == Path("/proc") else None)
        snap = inspect_proc(pid, proc_root=proc_root) if pid else None
        if snap is None:
            print(f"  {unit}: MainPID={pid or 'unavailable'}")
        else:
            print(
                f"  {unit}: PID={snap.pid} COMM={snap.comm} "
                f"VmRSS={snap.rss_mib:.1f} MiB VmSwap={snap.swap_mib:.1f} MiB "
                f"Nice={snap.nice} OOMScoreAdj={snap.oom_score_adj} cgroup={snap.cgroup}"
            )
    print("")
    preflight = check_orchestra_api_preflight(
        cgroup_root=cgroup_root,
        proc_root=proc_root,
        main_pid=main_pid,
        swap_threshold_mib=swap_threshold_mib,
    )
    _print_preflight(preflight)
    return 0


def _render_controller_dropin(src: Path, *, zero_swap: bool) -> str:
    text = src.read_text(encoding="utf-8")
    # Keep parent `orchestra.service` swap unlimited so `agents/workers` is never
    # swap-capped; `--zero-swap` applies `memory.swap.max=0` only to `orchestra-api`.
    text = re.sub(r"^MemorySwapMax=.*$", "MemorySwapMax=infinity", text, flags=re.MULTILINE)
    return text


def run_dry_run_or_apply(
    *,
    apply: bool,
    runner_only: bool,
    zero_swap: bool,
    systemd_dir: Path,
    cgroup_root: Path,
    proc_root: Path,
    sys_dev_block: Path,
    main_pid: int | None,
    swap_threshold_mib: float,
) -> int:
    deploy_systemd = REPO_ROOT / "deploy" / "systemd"
    ctrl_src = deploy_systemd / CONTROLLER_DROPIN_NAME
    runner_src = deploy_systemd / RUNNER_DROPIN_NAME
    ctrl_dst = systemd_dir / "orchestra.service.d" / CONTROLLER_DROPIN_NAME
    runner_dst = systemd_dir / "orchestra-runner.service.d" / RUNNER_DROPIN_NAME

    io_info = probe_io_max_support(cgroup_root=cgroup_root, sys_dev_block=sys_dev_block)
    preflight = check_orchestra_api_preflight(
        cgroup_root=cgroup_root,
        proc_root=proc_root,
        main_pid=main_pid,
        swap_threshold_mib=swap_threshold_mib,
    )

    mode = "apply" if apply else "dry-run"
    print(f"=== Orchestra Controller/Runner Isolation ({mode}) ===")
    print(f"Protected services (UNTOUCHED, never modified/restarted): {', '.join(PROTECTED_UNITS)}")
    print("Service restarts: NONE (script installs drop-ins + daemon-reload only)")
    print(
        f"Resolved whole-disk block device: {io_info['device'] or '(unresolved)'} "
        f"(io_controller={io_info['io_controller']}, io.max_supported={io_info['io_max_supported']}; "
        f"agents io.max disabled by default, opt-in via ORCHESTRA_RUNNER_AGENTS_IO_MAX)"
    )
    print("")
    print("Planned drop-in installations:")
    print(f"  1. {runner_src} -> {runner_dst}")
    if not runner_only:
        swap_note = (
            "parent MemorySwapMax=infinity; orchestra-api/memory.swap.max=0 (--zero-swap)"
            if zero_swap
            else "parent MemorySwapMax=infinity; orchestra-api/memory.swap.max=0 (gated subgroup)"
        )
        print(f"  2. {ctrl_src} -> {ctrl_dst} ({swap_note})")
    else:
        print("  2. (skipped by --runner-only) orchestra.service drop-in")
    print("")
    _print_preflight(preflight)

    if not apply:
        return 0

    if systemd_dir == Path("/etc/systemd/system") and os.geteuid() != 0:
        print("ERROR: --apply targeting /etc/systemd/system requires root (sudo).", file=sys.stderr)
        return 1

    if not runner_only and not preflight.ok:
        print(
            "ERROR: REFUSING to install 55-controller-protection.conf (MemorySwapMax) while "
            "orchestra-api fails pre-flight evacuation gate! Evacuate offending processes first "
            "(or use --runner-only to install runner isolation independently).",
            file=sys.stderr,
        )
        return 1

    if not runner_src.is_file() or (not runner_only and not ctrl_src.is_file()):
        print("ERROR: required drop-in template missing under deploy/systemd/.", file=sys.stderr)
        return 1

    def _install_file(dst: Path, content: str) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)

    _install_file(runner_dst, runner_src.read_text(encoding="utf-8"))
    print(f"Installed {runner_dst}")

    if not runner_only:
        _install_file(ctrl_dst, _render_controller_dropin(ctrl_src, zero_swap=zero_swap))
        print(f"Installed {ctrl_dst}")
        service_cg = cgroup_root / "system.slice" / "orchestra.service"
        subgroup_env = dict(os.environ)
        if zero_swap:
            subgroup_env["ORCHESTRA_API_MEMORY_SWAP_MAX"] = "0"
        subgroup_result = apply_controller_subgroup_limits(
            service=service_cg,
            root=cgroup_root,
            proc_root=proc_root,
            env=subgroup_env,
            swap_threshold_mib=swap_threshold_mib,
            main_pid=preflight.controller_pid,
        )
        print(
            f"Controller subgroup limits: applied={len(subgroup_result['applied'])} "
            f"skipped={len(subgroup_result['skipped'])} errors={len(subgroup_result['errors'])}"
        )
        for key, value in sorted(subgroup_result["applied"].items()):
            print(f"  APPLIED {key}={value}")
        for key, reason in sorted(subgroup_result["skipped"].items()):
            print(f"  SKIPPED {key}: {reason}")
        for key, err in sorted(subgroup_result["errors"].items()):
            print(f"  ERROR   {key}: {err}", file=sys.stderr)

    if systemd_dir == Path("/etc/systemd/system"):
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)
        print("Executed `systemctl daemon-reload` (no services restarted).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read-only pre-flight audit and plan (default).")
    mode.add_argument("--apply", action="store_true", help="Install drop-in(s) after passing pre-flight gate + daemon-reload (no restarts).")
    mode.add_argument("--verify", action="store_true", help="Read-only live cgroup, io.max, and VmSwap verification.")
    parser.add_argument("--runner-only", action="store_true", help="Install/plan only 55-runner-isolation.conf without touching orchestra.service.d.")
    parser.add_argument("--zero-swap", action="store_true", help="Force ORCHESTRA_API_MEMORY_SWAP_MAX=0 on the orchestra-api subgroup (parent stays MemorySwapMax=infinity so agents/workers is never swap-capped).")
    parser.add_argument("--systemd-dir", type=Path, default=Path("/etc/systemd/system"), help="Target systemd directory (default: /etc/systemd/system).")
    parser.add_argument("--cgroup-root", type=Path, default=Path("/sys/fs/cgroup"), help="cgroup v2 root (default: /sys/fs/cgroup).")
    parser.add_argument("--proc-root", type=Path, default=Path("/proc"), help="procfs root (default: /proc).")
    parser.add_argument("--sys-dev-block", type=Path, default=Path("/sys/dev/block"), help="sysfs block device root (default: /sys/dev/block).")
    parser.add_argument("--main-pid", type=int, default=None, help="Explicit orchestra.service MainPID override (for tests).")
    parser.add_argument("--swap-threshold-mib", type=float, default=DEFAULT_SWAP_THRESHOLD_MIB, help="Max allowed non-controller swap in orchestra-api (MiB).")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.verify:
        return run_verify(
            cgroup_root=args.cgroup_root,
            proc_root=args.proc_root,
            sys_dev_block=args.sys_dev_block,
            main_pid=args.main_pid,
            swap_threshold_mib=args.swap_threshold_mib,
        )
    return run_dry_run_or_apply(
        apply=bool(args.apply),
        runner_only=bool(args.runner_only),
        zero_swap=bool(args.zero_swap),
        systemd_dir=args.systemd_dir,
        cgroup_root=args.cgroup_root,
        proc_root=args.proc_root,
        sys_dev_block=args.sys_dev_block,
        main_pid=args.main_pid,
        swap_threshold_mib=args.swap_threshold_mib,
    )


if __name__ == "__main__":
    raise SystemExit(main())
