"""Zero-Downtime Step 3 (PR-3D): systemd convergence, cutover script, and runbook contracts."""
from __future__ import annotations

import grp
import json
import os
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy"
SCRIPTS_DIR = REPO_ROOT / "scripts"
DOCS_DIR = REPO_ROOT / "docs"

ORCHESTRA_UNIT = DEPLOY_DIR / "orchestra.service"
ORCHESTRA_SOCKET = DEPLOY_DIR / "orchestra.socket"
RUNNER_UNIT = DEPLOY_DIR / "orchestra-runner.service"
HUB_MUX_UNIT = DEPLOY_DIR / "agy-hub-mux.service"
PERSONAL_MUX_UNIT = DEPLOY_DIR / "agy-acp-mux.service"
HUB_TUNNEL_UNIT = DEPLOY_DIR / "orchestra-hub-tunnel.service"
STARTUP_ROLLBACK_DROPIN = DEPLOY_DIR / "orchestra-startup-rollback.conf"
POLKIT_RULE = DEPLOY_DIR / "polkit" / "60-orchestra-restart.rules"
CUTOVER_SCRIPT = SCRIPTS_DIR / "cutover_runner.sh"
RUNBOOK_DOC = DOCS_DIR / "runner-operations.md"


def _parse_systemd_unit(path: Path) -> dict[str, dict[str, list[str]]]:
    """Parse active (non-comment) systemd directives grouped by [Section]."""
    sections: dict[str, dict[str, list[str]]] = {}
    current: str | None = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        sections[current].setdefault(key.strip(), []).append(value.strip())
    return sections


def _parse_mem_gib(raw: str) -> float:
    """Parse a systemd memory specification (e.g. '3G', '512M') into GiB."""
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMGT])", raw.strip())
    assert m is not None, f"unrecognized systemd memory spec: {raw!r}"
    val = float(m.group(1))
    unit = m.group(2)
    scale = {"K": 1 / (1024 * 1024), "M": 1 / 1024, "G": 1.0, "T": 1024.0}
    return val * scale[unit]


def _adapt_unit_for_local_verify(unit_text: str) -> str:
    """Adapt host-specific user/path/envfile lines for local `systemd-analyze verify`."""
    user = pwd.getpwuid(os.getuid()).pw_name
    group = grp.getgrgid(os.getgid()).gr_name
    return (
        unit_text.replace("User=kesha", f"User={user}")
        .replace("Group=kesha", f"Group={group}")
        .replace("WorkingDirectory=/home/kesha/orchestra", f"WorkingDirectory={REPO_ROOT}")
        .replace("EnvironmentFile=/home/kesha/orchestra/.env", "EnvironmentFile=-/dev/null")
        .replace(
            "ExecStart=/home/kesha/orchestra/.venv/bin/python",
            f"ExecStart={sys.executable}",
        )
    )


def _init_bg_jobs_db(db_path: Path, rows: list[tuple[str, str, str, str, str]]) -> None:
    """Create a synthetic SQLite DB with Orchestra's real `bg_jobs` table schema."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE bg_jobs (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                config TEXT NOT NULL DEFAULT '{}',
                message TEXT NOT NULL DEFAULT '',
                target_session_id TEXT NOT NULL,
                target_name TEXT NOT NULL,
                target_scope TEXT NOT NULL,
                created_by_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','triggering','triggered','expired','cancelled','failed')),
                error TEXT,
                expires_at TEXT NOT NULL,
                trigger_at TEXT,
                created_at TEXT NOT NULL,
                triggered_at TEXT,
                last_output TEXT NOT NULL DEFAULT ''
            )
            """
        )
        for job_id, job_type, status, target_name, config_json in rows:
            conn.execute(
                """
                INSERT INTO bg_jobs (
                    id, type, config, message, target_session_id,
                    target_name, target_scope, status, expires_at, created_at
                ) VALUES (?, ?, ?, '', 'sess-1', ?, '/tmp/scope', ?, '2099-01-01T00:00:00+00:00', '2026-12-09T00:00:00+00:00')
                """,
                (job_id, job_type, config_json, target_name, status),
            )
        conn.commit()
    finally:
        conn.close()


# ── 1. Systemd Unit & Polkit Contracts + RAM Budget Envelope ─────────────────


def test_systemd_units_and_ram_budget_envelope():
    """Verify converged Step 3 unit contracts and total RAM envelope across all planes."""
    web = _parse_systemd_unit(ORCHESTRA_UNIT)
    runner = _parse_systemd_unit(RUNNER_UNIT)
    hub_mux = _parse_systemd_unit(HUB_MUX_UNIT)
    personal_mux = _parse_systemd_unit(PERSONAL_MUX_UNIT)

    # orchestra.service (post-Step-3 converged web plane)
    ws = web["Service"]
    assert ws["Type"] == ["notify"]
    assert ws["NotifyAccess"] == ["main"]
    assert ws["KillMode"] == ["control-group"]
    assert ws["SendSIGKILL"] == ["yes"]
    assert ws["Delegate"] == ["no"]
    assert ws["FileDescriptorStoreMax"] == ["0"]
    assert ws["OOMScoreAdjust"] == ["800"]
    assert ws["MemoryHigh"] == ["3G"]
    assert ws["MemoryMax"] == ["4G"]
    exec_start = ws["ExecStart"][-1]
    assert ".venv/bin/python -m uvicorn app.main:app --fd 3" in exec_start
    assert "uv run" not in exec_start

    web_raw = ORCHESTRA_UNIT.read_text(encoding="utf-8")
    for dropin in (
        "60-runtime-isolation.conf",
        "80-restart-backoff.conf",
        "95-startup-rollback.conf",
        "scripts/cutover_runner.sh",
    ):
        assert dropin in web_raw, f"deploy/orchestra.service should document compatibility with {dropin}"

    # orchestra-runner.service (pure-stdlib execution plane)
    ru = runner["Unit"]
    rs = runner["Service"]
    assert "PartOf" not in ru, "orchestra-runner.service MUST NOT be PartOf=orchestra.service"
    assert rs["Type"] == ["notify"]
    assert rs["NotifyAccess"] == ["main"]
    assert rs["Delegate"] == ["yes"]
    assert rs["DelegateSubgroup"] == ["runner"]
    assert rs["KillMode"] == ["mixed"]
    assert rs["SendSIGKILL"] == ["yes"]
    assert rs["UMask"] == ["0077"]
    assert rs["OOMScoreAdjust"] == ["800"]
    assert rs["MemoryHigh"] == ["10G"]
    assert rs["MemoryMax"] == ["12G"]

    # agy-hub-mux.service (dedicated Hub Gemini broker)
    hu = hub_mux["Unit"]
    hs = hub_mux["Service"]
    assert "PartOf" not in hu, "agy-hub-mux.service MUST NOT be PartOf=orchestra.service"
    assert hs["Type"] == ["notify"]
    assert hs["NotifyAccess"] == ["main"]
    assert hs["KillMode"] == ["mixed"]
    assert hs["UMask"] == ["0077"]
    assert hs["OOMScoreAdjust"] == ["900"]
    assert hs["MemoryHigh"] == ["3G"]
    assert hs["MemoryMax"] == ["4G"]

    # personal agy-acp-mux.service remains untouched
    ps = personal_mux["Service"]
    assert ps["MemoryHigh"] == ["512M"]
    assert ps["MemoryMax"] == ["768M"]
    assert ps["UMask"] == ["0077"]
    assert ps["KillMode"] == ["mixed"]

    # Converged VPS RAM budget sums cleanly inside the 23 GiB VPS envelope
    # leaving headroom for kernel + kesha-bot-vps.service + telegram-bot-api.service.
    total_high_gib = sum(
        _parse_mem_gib(svc["MemoryHigh"][-1]) for svc in (ws, rs, hs, ps)
    )
    total_max_gib = sum(
        _parse_mem_gib(svc["MemoryMax"][-1]) for svc in (ws, rs, hs, ps)
    )
    assert total_high_gib == pytest.approx(16.5, abs=1e-6)
    assert total_max_gib == pytest.approx(20.75, abs=1e-6)
    assert total_high_gib <= 18.0
    assert total_max_gib <= 22.0


def test_polkit_rule_is_narrowly_scoped_to_orchestra_restart():
    """Verify PR-1D polkit rule grants ONLY restart on orchestra.service to user kesha."""
    text = POLKIT_RULE.read_text(encoding="utf-8")
    # Strip block comments before checking executable JS lines.
    code = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    assert 'action.id === "org.freedesktop.systemd1.manage-units"' in code
    assert 'action.lookup("unit") === "orchestra.service"' in code
    assert 'action.lookup("verb") === "restart"' in code
    assert 'subject.user === "kesha"' in code
    assert "polkit.Result.YES" in code
    assert "*" not in code, "polkit rule must contain zero wildcards"


# ── 2. Real `systemd-analyze verify` Validation ──────────────────────────────


def test_systemd_analyze_verify_converged_units(tmp_path: Path):
    """Run real `systemd-analyze verify` across all converged Step 3 units & drop-ins."""
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze binary unavailable on this host")

    local_web = tmp_path / "orchestra.service"
    local_web.write_text(
        _adapt_unit_for_local_verify(ORCHESTRA_UNIT.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    local_sock = tmp_path / "orchestra.socket"
    local_sock.write_text(ORCHESTRA_SOCKET.read_text(encoding="utf-8"), encoding="utf-8")

    local_runner = tmp_path / "orchestra-runner.service"
    local_runner.write_text(
        _adapt_unit_for_local_verify(RUNNER_UNIT.read_text(encoding="utf-8")),
        encoding="utf-8",
    )

    local_hub_mux = tmp_path / "agy-hub-mux.service"
    local_hub_mux.write_text(
        _adapt_unit_for_local_verify(HUB_MUX_UNIT.read_text(encoding="utf-8")),
        encoding="utf-8",
    )

    # Provide drop-in directory combining 30-runner.conf, 35-runner-convergence.conf,
    # and 95-startup-rollback.conf (adapted executable path) to prove drop-in compatibility.
    dropin_dir = tmp_path / "orchestra.service.d"
    dropin_dir.mkdir()
    (dropin_dir / "30-runner.conf").write_text(
        "[Unit]\nWants=orchestra-runner.service\nAfter=orchestra-runner.service\n"
        "[Service]\nEnvironment=ORCHESTRA_RUNNER_BG_RUN=1\n"
        "Environment=ORCHESTRA_RUNNER_RUNTIMES=codex,grok\n",
        encoding="utf-8",
    )
    (dropin_dir / "95-startup-rollback.conf").write_text(
        STARTUP_ROLLBACK_DROPIN.read_text(encoding="utf-8").replace(
            "/usr/bin/python3 /usr/local/libexec/orchestra-startup-rollback.py",
            f"{sys.executable} {REPO_ROOT / 'scripts' / 'startup_rollback.py'}",
        ),
        encoding="utf-8",
    )

    # Verify web + socket + drop-ins + runner + hub-mux together.
    units_to_verify = [str(local_web), str(local_sock), str(local_runner), str(local_hub_mux)]
    if HUB_TUNNEL_UNIT.is_file():
        local_tunnel = tmp_path / "orchestra-hub-tunnel.service"
        local_tunnel.write_text(
            _adapt_unit_for_local_verify(HUB_TUNNEL_UNIT.read_text(encoding="utf-8")),
            encoding="utf-8",
        )
        units_to_verify.append(str(local_tunnel))

    proc = subprocess.run(
        ["systemd-analyze", "verify", *units_to_verify],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"systemd-analyze verify failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


# ── 3. `scripts/cutover_runner.sh` Syntax, Dry-Run, and `--check-legacy-bg` ──


def test_cutover_runner_script_syntax_and_dry_run():
    """Verify cutover_runner.sh is executable, valid bash, non-root safe for --dry-run."""
    assert CUTOVER_SCRIPT.is_file()
    assert bool(CUTOVER_SCRIPT.stat().st_mode & stat.S_IXUSR), "cutover_runner.sh must be executable"

    subprocess.run(["bash", "-n", str(CUTOVER_SCRIPT)], check=True, timeout=15)

    dry = subprocess.run(
        [str(CUTOVER_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    out = dry.stdout
    for expected in (
        "orchestra.service:        MemoryHigh=3G MemoryMax=4G",
        "orchestra-runner.service: MemoryHigh=10G MemoryMax=12G",
        "agy-hub-mux.service:      MemoryHigh=3G MemoryMax=4G",
        "agy-acp-mux.service:      UNTOUCHED (personal/Kesha 512M/768M)",
        "kesha-bot-vps.service:    UNTOUCHED",
        "telegram-bot-api.service: UNTOUCHED",
        "30-runner.conf",
        "35-runner-convergence.conf",
        "95-startup-rollback.conf",
        "ORCHESTRA_RUNNER_BG_RUN=1",
        "ORCHESTRA_RUNNER_RUNTIMES=codex,grok",
        "ORCHESTRA_RUNNER_BG_RUN=0",
        "KillMode=process",
        "KillMode=control-group",
        "Delegate=no",
        "--check-legacy-bg",
    ):
        assert expected in out, f"missing {expected!r} in --dry-run output"

    if os.geteuid() != 0:
        for privileged_flag in ("--apply", "--converge-killmode", "--rollback"):
            res = subprocess.run(
                [str(CUTOVER_SCRIPT), privileged_flag],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert res.returncode != 0, f"{privileged_flag} must refuse non-root execution"
            assert "requires sudo" in res.stderr


def test_check_legacy_bg_passes_when_empty_or_runner_backed(tmp_path: Path):
    """--check-legacy-bg exits 0 when 0 legacy active bg_run rows and 0 stray PIDs exist."""
    db_path = tmp_path / "orchestra.db"
    cg_path = tmp_path / "cgroup.procs"

    _init_bg_jobs_db(
        db_path,
        rows=[
            # Terminal legacy bg_run rows (already finished -> safe)
            ("legacy-done", "run", "triggered", "worker-a", json.dumps({"_process": {"pid": 1001}})),
            ("legacy-cancel", "run", "cancelled", "worker-a", json.dumps({"_process": {"pid": 1002}})),
            ("legacy-fail", "run", "failed", "worker-a", json.dumps({})),
            # Active non-run job types (timer/cron -> not bg_run -> safe)
            ("timer-1", "timer", "active", "orch-1", json.dumps({"delay_seconds": 60})),
            ("cron-1", "cron", "active", "orch-1", json.dumps({"cron_expr": "*/5 * * * *"})),
            # Active & triggering runner-backed bg_run rows (safe!)
            (
                "runner-active",
                "run",
                "active",
                "worker-b",
                json.dumps(
                    {
                        "command": "pytest",
                        "_process": {
                            "executor": "runner",
                            "runner_job_id": "bg:runner-active",
                            "pid": 2001,
                        },
                    }
                ),
            ),
            (
                "runner-trig",
                "run",
                "triggering",
                "worker-b",
                json.dumps(
                    {
                        "command": "make test",
                        "_process": {
                            "executor": "runner",
                            "runner_job_id": "bg:runner-trig",
                            "pid": 2002,
                        },
                    }
                ),
            ),
        ],
    )
    cg_path.write_text("", encoding="utf-8")

    # Empty cgroup.procs -> PASS
    res = subprocess.run(
        [
            str(CUTOVER_SCRIPT),
            "--check-legacy-bg",
            "--db",
            str(db_path),
            "--cgroup-procs",
            str(cg_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"expected exit 0, got {res.returncode}: {res.stdout}\n{res.stderr}"
    assert "runner_active_bg_run=2" in res.stdout
    assert "legacy_active_bg_run=0" in res.stdout
    assert "PASS:" in res.stdout

    # cgroup.procs containing ONLY orchestra.service MainPID -> PASS
    cg_path.write_text("12345\n", encoding="utf-8")
    res_main = subprocess.run(
        [
            str(CUTOVER_SCRIPT),
            "--check-legacy-bg",
            "--db",
            str(db_path),
            "--cgroup-procs",
            str(cg_path),
            "--main-pid",
            "12345",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_main.returncode == 0, f"MainPID should be excluded: {res_main.stdout}\n{res_main.stderr}"


@pytest.mark.parametrize(
    ("case_id", "status", "cfg"),
    [
        ("legacy-active-pid", "active", json.dumps({"command": "sleep 60", "_process": {"pid": 4242, "out": "/tmp/o"}})),
        ("legacy-triggering-no-proc", "triggering", json.dumps({"command": "sleep 60"})),
        ("runner-missing-job-id", "active", json.dumps({"_process": {"executor": "runner", "runner_job_id": ""}})),
        ("corrupt-json-config", "active", "{not-valid-json"),
    ],
)
def test_check_legacy_bg_fails_on_legacy_or_ambiguous_bg_run_row(
    tmp_path: Path, case_id: str, status: str, cfg: str
):
    """--check-legacy-bg MUST fail closed (non-zero) if any legacy/non-runner bg_run row is active."""
    db_path = tmp_path / f"{case_id}.db"
    cg_path = tmp_path / f"{case_id}.procs"
    cg_path.write_text("", encoding="utf-8")
    _init_bg_jobs_db(db_path, rows=[(case_id, "run", status, "worker-x", cfg)])

    res = subprocess.run(
        [
            str(CUTOVER_SCRIPT),
            "--check-legacy-bg",
            "--db",
            str(db_path),
            "--cgroup-procs",
            str(cg_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode != 0, f"{case_id} should have failed gate: {res.stdout}\n{res.stderr}"
    assert case_id in res.stderr
    assert "legacy_active_bg_run=1" in res.stdout


def test_check_legacy_bg_fails_on_stray_cgroup_pid_and_missing_db(tmp_path: Path):
    """--check-legacy-bg MUST fail if a stray PID remains in cgroup.procs or DB is missing."""
    db_path = tmp_path / "clean.db"
    cg_path = tmp_path / "cgroup.procs"
    _init_bg_jobs_db(db_path, rows=[])
    cg_path.write_text("12345\n54321\n", encoding="utf-8")

    res = subprocess.run(
        [
            str(CUTOVER_SCRIPT),
            "--check-legacy-bg",
            "--db",
            str(db_path),
            "--cgroup-procs",
            str(cg_path),
            "--main-pid",
            "12345",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode != 0
    assert "54321" in res.stderr
    assert "blocking_cgroup_pids=1" in res.stdout

    missing = subprocess.run(
        [str(CUTOVER_SCRIPT), "--check-legacy-bg", "--db", str(tmp_path / "missing.db")],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert missing.returncode != 0


# ── 4. N/N-1 Rollback Drill & Runbook Contract ───────────────────────────────


def test_runbook_and_rollback_drill_contracts():
    """Verify docs/runner-operations.md and cutover_runner.sh cover all flags and never touch protected services."""
    doc = RUNBOOK_DOC.read_text(encoding="utf-8")
    for required in (
        # Complete cutover sequence
        "60-orchestra-restart.rules",
        "agy-acp-mux.service",
        "cutover_hub_acp_mux.sh",
        "cutover_runner.sh --apply",
        "48",
        "cutover_runner.sh --check-legacy-bg",
        "cutover_runner.sh --converge-killmode",
        "cutover_runner.sh --rollback",
        # All 5 Zero-Downtime feature flags
        "ORCHESTRA_PLANNED_RESTART_VIA_SYSTEMCTL",
        "ORCHESTRA_ACP_DETACH_GRACE_S",
        "ORCHESTRA_HUB_ACP_MUX",
        "ORCHESTRA_RUNNER_BG_RUN",
        "ORCHESTRA_RUNNER_RUNTIMES",
        # N/N-1 rollback invariants
        "WorkspaceState",
        "active-run.json",
        "rt:*",
        "idx_logs_runtime_event",
        "ORCHESTRA_RUNNER_BG_RUN=0",
        'ORCHESTRA_RUNNER_RUNTIMES=""',
        # Startup rollback & tag checklist
        "95-startup-rollback.conf",
        "last-known-good",
        # Incident troubleshooting
        "data/.web-writer.lock",
        "UNKNOWN_SUBMISSION",
        "RuntimeReceiptConflictError",
        # Protected services explicitly untouched
        "kesha-bot-vps.service",
        "telegram-bot-api.service",
    ):
        assert required in doc, f"docs/runner-operations.md missing required item: {required!r}"

    # Zero non-loopback IPv4 literals in operator runbook.
    ipv4_matches = re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", doc)
    non_loopback = [ip for ip in ipv4_matches if ip != "127.0.0.1"]
    assert non_loopback == [], f"unexpected non-loopback IPs in runbook: {non_loopback}"

    # Verify cutover_runner.sh NEVER issues mutating systemctl commands against protected services.
    script_lines = [
        line.strip()
        for line in CUTOVER_SCRIPT.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    protected = ("kesha-bot-vps", "agy-acp-mux", "telegram-bot-api")
    mutating_re = re.compile(
        r"\bsystemctl\s+(?:stop|restart|reload|disable|enable|mask|kill|set-property)\b"
    )
    for line in script_lines:
        if mutating_re.search(line):
            for svc in protected:
                assert svc not in line, f"cutover_runner.sh must never mutate {svc}: {line}"
