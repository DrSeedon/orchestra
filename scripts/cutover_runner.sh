#!/usr/bin/env bash
# Zero-Downtime Step 3 (PR-3D) cutover, legacy-bg preflight gate, KillMode
# convergence, and rollback script for `orchestra-runner.service` & `orchestra.service`.
#
# Usage:
#   ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_runner.sh --dry-run
#   ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_runner.sh --check-legacy-bg [--db <path>] [--cgroup-procs <path>] [--main-pid <pid>]
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_runner.sh --apply
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_runner.sh --converge-killmode
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_runner.sh --rollback
#
# Safety guarantees:
#   - Leaves `kesha-bot-vps.service`, personal `agy-acp-mux.service` (512M/768M),
#     and `telegram-bot-api` 100% untouched (never stopped, restarted, or re-budgeted).
#   - `--apply` preserves `KillMode=process` on `orchestra.service` until post-48h-soak
#     `--converge-killmode` passes the `--check-legacy-bg` gate (0 legacy bg_run PIDs).
#   - Timestamped backup of unit, drop-ins, and live RAM/KillMode properties before any change.
#   - Instant rollback via `--rollback` (removes `30-runner.conf` -> ORCHESTRA_RUNNER_BG_RUN=0,
#     ORCHESTRA_RUNNER_RUNTIMES="", restores RAM caps & KillMode, stops runner cleanly).
set -euo pipefail

REPO="${ORCHESTRA_REPO:-${ORCHESTRA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}}"
RUNNER_UNIT_NAME="orchestra-runner.service"
RUNNER_UNIT_SRC="$REPO/deploy/$RUNNER_UNIT_NAME"
RUNNER_UNIT_DST="/etc/systemd/system/$RUNNER_UNIT_NAME"
RUNNER_SOCK="/run/orchestra-runner/runner.sock"
RUNNER_STATE_DIR="/var/lib/orchestra-runner"

WEB_UNIT_NAME="orchestra.service"
WEB_UNIT_SRC="$REPO/deploy/$WEB_UNIT_NAME"
WEB_UNIT_DST="/etc/systemd/system/$WEB_UNIT_NAME"
DROPIN_DIR="/etc/systemd/system/orchestra.service.d"
RUNNER_DROPIN_DST="$DROPIN_DIR/30-runner.conf"
CONVERGE_DROPIN_DST="$DROPIN_DIR/35-runner-convergence.conf"
ROLLBACK_DROPIN_SRC="$REPO/deploy/orchestra-startup-rollback.conf"
ROLLBACK_DROPIN_DST="$DROPIN_DIR/95-startup-rollback.conf"

BACKUP_ROOT="/var/backups/orchestra-step3"
LATEST_BACKUP_PTR="$BACKUP_ROOT/latest-backup.path"

WEB_NEW_MEM_HIGH="3G"
WEB_NEW_MEM_MAX="4G"
RUNNER_MEM_HIGH="10G"
RUNNER_MEM_MAX="12G"
HUB_MUX_MEM_HIGH="3G"
HUB_MUX_MEM_MAX="4G"
DEFAULT_ROLLBACK_HIGH="11G"
DEFAULT_ROLLBACK_MAX="13G"
DEFAULT_ROLLBACK_KILLMODE="process"
DEFAULT_ROLLBACK_DELEGATE="yes"

DEFAULT_DB_PATH="$REPO/data/orchestra.db"
DEFAULT_CGROUP_API_PROCS="/sys/fs/cgroup/system.slice/orchestra.service/orchestra-api/cgroup.procs"
DEFAULT_CGROUP_JOBS_PROCS="/sys/fs/cgroup/system.slice/orchestra.service/agents/jobs/cgroup.procs"

MODE=""
DB_PATH=""
DB_EXPLICIT=0
CGROUP_PROCS_PATH=""
CGROUP_EXPLICIT=0
MAIN_PID_OVERRIDE=""

usage() {
    cat >&2 <<EOF
Usage: $0 <mode> [options]

Modes:
  --dry-run             Print full Step 3 cutover plan, RAM split, and drop-in paths (non-root safe)
  --check-legacy-bg     Verify 0 legacy pre-cutover bg_run rows/PIDs remain in orchestra.service (non-root safe)
  --apply               Install & start orchestra-runner.service, enable 30-runner.conf, re-budget RAM (requires root)
  --converge-killmode   Post-48h-soak gate: run --check-legacy-bg, converge KillMode=control-group & Delegate=no (requires root)
  --rollback            Remove 30-runner.conf & 35-runner-convergence.conf, restore RAM/KillMode, stop runner (requires root)

Options (for --check-legacy-bg):
  --db <path>             Override SQLite orchestra.db path (default: $DEFAULT_DB_PATH)
  --cgroup-procs <path>   Override orchestra-api cgroup.procs path (default: $DEFAULT_CGROUP_API_PROCS)
  --main-pid <pid>        Override orchestra.service MainPID to exclude from cgroup.procs check
EOF
}

set_mode() {
    if [[ -n "$MODE" ]]; then
        echo "ERROR: multiple modes specified ($MODE and $1)" >&2
        usage
        exit 2
    fi
    MODE="$1"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run|--check-legacy-bg|--apply|--converge-killmode|--rollback)
            set_mode "$1"
            shift
            ;;
        --db)
            [[ $# -ge 2 ]] || { echo "ERROR: --db requires a path argument" >&2; exit 2; }
            DB_PATH="$2"
            DB_EXPLICIT=1
            shift 2
            ;;
        --db=*)
            DB_PATH="${1#*=}"
            DB_EXPLICIT=1
            shift
            ;;
        --cgroup-procs)
            [[ $# -ge 2 ]] || { echo "ERROR: --cgroup-procs requires a path argument" >&2; exit 2; }
            CGROUP_PROCS_PATH="$2"
            CGROUP_EXPLICIT=1
            shift 2
            ;;
        --cgroup-procs=*)
            CGROUP_PROCS_PATH="${1#*=}"
            CGROUP_EXPLICIT=1
            shift
            ;;
        --main-pid)
            [[ $# -ge 2 ]] || { echo "ERROR: --main-pid requires a PID argument" >&2; exit 2; }
            MAIN_PID_OVERRIDE="$2"
            shift 2
            ;;
        --main-pid=*)
            MAIN_PID_OVERRIDE="${1#*=}"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $1" >&2
            usage
            exit 2
            ;;
    esac
done

if [[ -z "$MODE" ]]; then
    usage
    exit 2
fi

require_root() {
    if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
        echo "ERROR: $MODE requires sudo (root)" >&2
        exit 1
    fi
}

print_plan() {
    cat <<EOF
[dry-run] Zero-Downtime Step 3 (PR-3D) cutover plan (orchestra-runner.service)
  Runner unit source:       $RUNNER_UNIT_SRC
  Runner unit destination:  $RUNNER_UNIT_DST
  Runner socket:            $RUNNER_SOCK (mode 0600, owner kesha:kesha)
  Runner state directory:   $RUNNER_STATE_DIR (mode 0700, owner kesha:kesha)
  Web unit source:          $WEB_UNIT_SRC
  Web unit destination:     $WEB_UNIT_DST
  Runner drop-in:           $RUNNER_DROPIN_DST (ORCHESTRA_RUNNER_BG_RUN=1, ORCHESTRA_RUNNER_RUNTIMES=codex,grok)
  Convergence drop-in:      $CONVERGE_DROPIN_DST (KillMode=control-group, Delegate=no, MemoryHigh=$WEB_NEW_MEM_HIGH, MemoryMax=$WEB_NEW_MEM_MAX)
  Startup rollback drop-in: $ROLLBACK_DROPIN_DST (V-1383, from $ROLLBACK_DROPIN_SRC)
  Timestamped backup root:  $BACKUP_ROOT/<YYYYMMDD-HHMMSS>

  Converged VPS RAM split (via systemctl set-property + units):
    orchestra.service:        MemoryHigh=$WEB_NEW_MEM_HIGH MemoryMax=$WEB_NEW_MEM_MAX OOMScoreAdjust=800 (web plane)
    orchestra-runner.service: MemoryHigh=$RUNNER_MEM_HIGH MemoryMax=$RUNNER_MEM_MAX OOMScoreAdjust=800 (children 1000)
    agy-hub-mux.service:      MemoryHigh=$HUB_MUX_MEM_HIGH MemoryMax=$HUB_MUX_MEM_MAX OOMScoreAdjust=900 (Hub Gemini)
    agy-acp-mux.service:      UNTOUCHED (personal/Kesha 512M/768M)
    kesha-bot-vps.service:    UNTOUCHED
    telegram-bot-api.service: UNTOUCHED

  Phase 1 — Apply (--apply, requires root):
    1. Back up live $WEB_UNIT_DST, $DROPIN_DIR/*.conf, and systemctl show (MemoryHigh/MemoryMax/KillMode/Delegate) into $BACKUP_ROOT/<timestamp>.
    2. Install $RUNNER_UNIT_DST (0644), daemon-reload, enable --now $RUNNER_UNIT_NAME.
    3. Verify $RUNNER_UNIT_NAME active and Unix socket $RUNNER_SOCK listening (mode 0600, owner kesha:kesha).
    4. Write $RUNNER_DROPIN_DST (Wants=$RUNNER_UNIT_NAME, After=$RUNNER_UNIT_NAME, ORCHESTRA_RUNNER_BG_RUN=1, ORCHESTRA_RUNNER_RUNTIMES=codex,grok).
    5. Apply RAM re-budget: systemctl set-property orchestra.service MemoryHigh=$WEB_NEW_MEM_HIGH MemoryMax=$WEB_NEW_MEM_MAX.
    6. Keep KillMode=process intact on orchestra.service until post-48h-soak --converge-killmode.
    7. daemon-reload and restart orchestra.service (soft-drain via API preferred when live).

  Phase 2 — 48h Soak & Legacy Preflight Gate (--check-legacy-bg, read-only):
    1. Verify 0 active/triggering legacy non-runner bg_jobs (type='run') in $DEFAULT_DB_PATH.
    2. Verify 0 legacy pre-cutover bg_run PIDs remain inside orchestra.service cgroups ($DEFAULT_CGROUP_API_PROCS / $DEFAULT_CGROUP_JOBS_PROCS).

  Phase 3 — KillMode & Delegate Convergence (--converge-killmode, post-48h-soak, requires root):
    1. Run --check-legacy-bg gate first (refuses if >0 legacy bg_run rows or PIDs remain).
    2. Write $CONVERGE_DROPIN_DST (KillMode=control-group, SendSIGKILL=yes, Delegate=no, MemoryHigh=$WEB_NEW_MEM_HIGH, MemoryMax=$WEB_NEW_MEM_MAX).
    3. Reconcile $WEB_UNIT_DST from $WEB_UNIT_SRC (after systemd-analyze verify) and apply systemctl set-property RAM caps.
    4. daemon-reload, restart orchestra.service, verify KillMode=control-group & Delegate=no.
    5. Print operator reminders for $ROLLBACK_DROPIN_DST (V-1383) and refreshing refs/tags/last-known-good.

  Instant Rollback (--rollback, requires root):
    1. Remove $RUNNER_DROPIN_DST (ORCHESTRA_RUNNER_BG_RUN=0, ORCHESTRA_RUNNER_RUNTIMES="") and $CONVERGE_DROPIN_DST.
    2. Restore backed-up orchestra.service unit, KillMode, Delegate, and MemoryHigh/MemoryMax from latest backup.
    3. daemon-reload, stop & disable $RUNNER_UNIT_NAME cleanly.
    4. Restart orchestra.service (kesha-bot-vps.service, personal agy-acp-mux.service, and telegram-bot-api 100% untouched).
EOF
}

check_legacy_bg() {
    local db_file="${DB_PATH:-$DEFAULT_DB_PATH}"
    local cg_file="$CGROUP_PROCS_PATH"
    local main_pid="$MAIN_PID_OVERRIDE"

    # In live mode (neither --db nor --cgroup-procs overridden), inspect live cgroups too.
    if [[ "$CGROUP_EXPLICIT" -eq 0 && "$DB_EXPLICIT" -eq 0 ]]; then
        if [[ -z "$main_pid" ]] && command -v systemctl >/dev/null 2>&1; then
            main_pid="$(systemctl show -p MainPID --value "$WEB_UNIT_NAME" 2>/dev/null || true)"
            if [[ "$main_pid" == "0" ]]; then
                main_pid=""
            fi
        fi
    fi

    python3 -I - "$db_file" "$DB_EXPLICIT" "$cg_file" "$CGROUP_EXPLICIT" "$main_pid" "$DEFAULT_CGROUP_API_PROCS" "$DEFAULT_CGROUP_JOBS_PROCS" <<'PY'
import json
import os
import sqlite3
import sys
from pathlib import Path

(
    db_file,
    db_explicit_s,
    cg_file,
    cg_explicit_s,
    main_pid_s,
    default_api_procs,
    default_jobs_procs,
) = sys.argv[1:8]

db_explicit = db_explicit_s == "1"
cg_explicit = cg_explicit_s == "1"
main_pid = int(main_pid_s) if main_pid_s.isdigit() and int(main_pid_s) > 0 else None

db_path = Path(db_file)
if not db_path.is_file():
    print(f"[check-legacy-bg] FAIL: SQLite database not found: {db_path}", file=sys.stderr)
    sys.exit(1)

legacy_rows: list[dict] = []
runner_rows: list[str] = []
legacy_db_pids: set[int] = set()

try:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
except sqlite3.Error as exc:
    print(f"[check-legacy-bg] FAIL: unable to open SQLite database {db_path}: {exc}", file=sys.stderr)
    sys.exit(1)

try:
    tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bg_jobs'"
    ).fetchone()
    if tbl is None:
        print(f"[check-legacy-bg] FAIL: bg_jobs table missing in {db_path}", file=sys.stderr)
        sys.exit(1)

    rows = conn.execute(
        "SELECT id, status, target_name, config FROM bg_jobs "
        "WHERE type = 'run' AND status IN ('active', 'triggering')"
    ).fetchall()
finally:
    conn.close()

for row in rows:
    job_id = str(row["id"])
    status = str(row["status"])
    target_name = str(row["target_name"] or "")
    raw_cfg = row["config"] or "{}"
    try:
        cfg = json.loads(raw_cfg)
    except Exception:
        legacy_rows.append(
            {"id": job_id, "status": status, "target": target_name, "pid": None, "reason": "invalid_config_json"}
        )
        continue

    proc = cfg.get("_process") if isinstance(cfg, dict) else None
    is_runner = (
        isinstance(proc, dict)
        and proc.get("executor") == "runner"
        and isinstance(proc.get("runner_job_id"), str)
        and bool(proc.get("runner_job_id").strip())
    )
    if is_runner:
        runner_rows.append(job_id)
    else:
        pid_val = proc.get("pid") if isinstance(proc, dict) else None
        pid_int = int(pid_val) if isinstance(pid_val, int) and pid_val > 0 else None
        if pid_int is not None:
            legacy_db_pids.add(pid_int)
        legacy_rows.append(
            {
                "id": job_id,
                "status": status,
                "target": target_name,
                "pid": pid_int,
                "reason": "non_runner_bg_run",
            }
        )

def _read_pids(path: Path) -> list[int]:
    pids: list[int] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not line.isdigit():
            raise ValueError(f"non-integer PID entry {line!r} in {path}")
        pids.append(int(line))
    return pids

blocking_cgroup_pids: list[tuple[str, int, str]] = []
cgroup_note = ""

if cg_explicit:
    cg_path = Path(cg_file)
    if not cg_path.is_file():
        print(f"[check-legacy-bg] FAIL: --cgroup-procs file not found: {cg_path}", file=sys.stderr)
        sys.exit(1)
    try:
        pids = _read_pids(cg_path)
    except Exception as exc:
        print(f"[check-legacy-bg] FAIL: unable to read {cg_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    for pid in pids:
        if main_pid is not None and pid == main_pid:
            continue
        blocking_cgroup_pids.append((str(cg_path), pid, "non_main_pid_in_override_cgroup"))
    cgroup_note = f"checked override {cg_path} (total_pids={len(pids)}, main_pid={main_pid})"
elif db_explicit:
    cgroup_note = "skipped (--db override without --cgroup-procs)"
else:
    checked_paths: list[str] = []
    jobs_cg = Path(default_jobs_procs)
    if jobs_cg.is_file():
        checked_paths.append(str(jobs_cg))
        for pid in _read_pids(jobs_cg):
            if main_pid is not None and pid == main_pid:
                continue
            blocking_cgroup_pids.append((str(jobs_cg), pid, "legacy_agents_jobs_cgroup"))

    api_cg = Path(default_api_procs)
    if api_cg.is_file():
        checked_paths.append(str(api_cg))
        for pid in _read_pids(api_cg):
            if main_pid is not None and pid == main_pid:
                continue
            reason = ""
            if pid in legacy_db_pids:
                reason = "matches_legacy_bg_jobs_pid"
            else:
                try:
                    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
                except OSError:
                    cmdline = ""
                if "orchestra-run" in cmdline or "pidfd_exec.py" in cmdline:
                    reason = "legacy_bg_run_cmdline"
            if reason:
                blocking_cgroup_pids.append((str(api_cg), pid, reason))

    if checked_paths:
        cgroup_note = f"checked {', '.join(checked_paths)} (main_pid={main_pid})"
    else:
        cgroup_note = "no live orchestra.service cgroup.procs files present"

print(
    f"[check-legacy-bg] db={db_path} runner_active_bg_run={len(runner_rows)} "
    f"legacy_active_bg_run={len(legacy_rows)} blocking_cgroup_pids={len(blocking_cgroup_pids)} "
    f"cgroup=({cgroup_note})"
)

if legacy_rows or blocking_cgroup_pids:
    for item in legacy_rows:
        print(
            f"  BLOCKING legacy bg_jobs row: id={item['id']} status={item['status']} "
            f"target={item['target']} pid={item['pid']} reason={item['reason']}",
            file=sys.stderr,
        )
    for src, pid, reason in blocking_cgroup_pids:
        print(
            f"  BLOCKING cgroup PID: pid={pid} source={src} reason={reason}",
            file=sys.stderr,
        )
    print(
        "[check-legacy-bg] FAIL: legacy pre-cutover bg_run jobs/PIDs still present; "
        "refusing KillMode=control-group convergence.",
        file=sys.stderr,
    )
    sys.exit(1)

print("[check-legacy-bg] PASS: 0 legacy pre-cutover bg_run rows and 0 blocking cgroup PIDs.")
PY
}

backup_current_state() {
    local ts backup_dir cur_high cur_max cur_killmode cur_delegate
    ts="$(date -u +%Y%m%d-%H%M%S)"
    backup_dir="$BACKUP_ROOT/$ts"
    mkdir -p "$backup_dir/orchestra.service.d"
    chmod 0700 "$BACKUP_ROOT" "$backup_dir"

    if [[ -f "$WEB_UNIT_DST" ]]; then
        cp -a "$WEB_UNIT_DST" "$backup_dir/$WEB_UNIT_NAME"
    fi
    if [[ -d "$DROPIN_DIR" ]]; then
        shopt -s nullglob
        local f
        for f in "$DROPIN_DIR"/*.conf; do
            cp -a "$f" "$backup_dir/orchestra.service.d/"
        done
        shopt -u nullglob
    fi

    cur_high="$(systemctl show -p MemoryHigh --value "$WEB_UNIT_NAME" 2>/dev/null || true)"
    cur_max="$(systemctl show -p MemoryMax --value "$WEB_UNIT_NAME" 2>/dev/null || true)"
    cur_killmode="$(systemctl show -p KillMode --value "$WEB_UNIT_NAME" 2>/dev/null || true)"
    cur_delegate="$(systemctl show -p Delegate --value "$WEB_UNIT_NAME" 2>/dev/null || true)"

    cat > "$backup_dir/ram-and-killmode.env" <<EOF
PREV_MEMORY_HIGH=${cur_high:-$DEFAULT_ROLLBACK_HIGH}
PREV_MEMORY_MAX=${cur_max:-$DEFAULT_ROLLBACK_MAX}
PREV_KILLMODE=${cur_killmode:-$DEFAULT_ROLLBACK_KILLMODE}
PREV_DELEGATE=${cur_delegate:-$DEFAULT_ROLLBACK_DELEGATE}
BACKUP_TIMESTAMP=$ts
EOF
    chmod 0600 "$backup_dir/ram-and-killmode.env"
    printf '%s\n' "$backup_dir" > "$LATEST_BACKUP_PTR"
    chmod 0600 "$LATEST_BACKUP_PTR"
    echo "[runner-cutover] Backed up current unit, drop-ins, and properties to $backup_dir"
}

verify_runner_socket() {
    local deadline=$((SECONDS + 15))
    while [[ $SECONDS -lt $deadline ]]; do
        if systemctl is-active --quiet "$RUNNER_UNIT_NAME" && [[ -S "$RUNNER_SOCK" ]]; then
            local mode owner
            mode="$(stat -c '%a' "$RUNNER_SOCK")"
            owner="$(stat -c '%U:%G' "$RUNNER_SOCK")"
            if [[ "$mode" != "600" ]]; then
                echo "[runner-cutover] ERROR: $RUNNER_SOCK mode is $mode (expected 600)" >&2
                return 1
            fi
            if [[ "$owner" != "kesha:kesha" ]]; then
                echo "[runner-cutover] ERROR: $RUNNER_SOCK owner is $owner (expected kesha:kesha)" >&2
                return 1
            fi
            return 0
        fi
        sleep 0.5
    done
    echo "[runner-cutover] ERROR: $RUNNER_UNIT_NAME did not expose $RUNNER_SOCK within 15s" >&2
    return 1
}

rollback() {
    require_root
    echo "[runner-cutover] Rolling back Step 3 runner integration (ORCHESTRA_RUNNER_BG_RUN=0, ORCHESTRA_RUNNER_RUNTIMES=\"\")..."
    rm -f "$RUNNER_DROPIN_DST" "$CONVERGE_DROPIN_DST"

    local backup_dir=""
    if [[ -f "$LATEST_BACKUP_PTR" ]]; then
        backup_dir="$(tr -d '\r\n' < "$LATEST_BACKUP_PTR")"
    fi

    local restore_high="$DEFAULT_ROLLBACK_HIGH"
    local restore_max="$DEFAULT_ROLLBACK_MAX"
    local restore_killmode="$DEFAULT_ROLLBACK_KILLMODE"
    local restore_delegate="$DEFAULT_ROLLBACK_DELEGATE"

    if [[ -n "$backup_dir" && -d "$backup_dir" ]]; then
        if [[ -f "$backup_dir/$WEB_UNIT_NAME" ]]; then
            echo "[runner-cutover] Restoring $WEB_UNIT_DST from $backup_dir/$WEB_UNIT_NAME..."
            install -m 0644 "$backup_dir/$WEB_UNIT_NAME" "$WEB_UNIT_DST"
        fi
        if [[ -f "$backup_dir/ram-and-killmode.env" ]]; then
            # shellcheck disable=SC1090
            source "$backup_dir/ram-and-killmode.env" || true
            restore_high="${PREV_MEMORY_HIGH:-$restore_high}"
            restore_max="${PREV_MEMORY_MAX:-$restore_max}"
            restore_killmode="${PREV_KILLMODE:-$restore_killmode}"
            restore_delegate="${PREV_DELEGATE:-$restore_delegate}"
        fi
    fi

    echo "[runner-cutover] Restoring $WEB_UNIT_NAME RAM ($restore_high / $restore_max) and KillMode=$restore_killmode Delegate=$restore_delegate..."
    systemctl set-property "$WEB_UNIT_NAME" "MemoryHigh=$restore_high" "MemoryMax=$restore_max" || true

    # If KillMode was previously `process` and the restored unit has control-group,
    # write a temporary rollback drop-in so KillMode is preserved cleanly.
    if [[ "$restore_killmode" == "process" ]]; then
        mkdir -p "$DROPIN_DIR"
        cat > "$DROPIN_DIR/35-runner-rollback-killmode.conf" <<EOF
# Temporary rollback safety drop-in restored by scripts/cutover_runner.sh --rollback
[Service]
KillMode=$restore_killmode
Delegate=$restore_delegate
EOF
        chmod 0644 "$DROPIN_DIR/35-runner-rollback-killmode.conf"
    fi

    systemctl daemon-reload
    echo "[runner-cutover] Stopping and disabling $RUNNER_UNIT_NAME..."
    systemctl stop "$RUNNER_UNIT_NAME" 2>/dev/null || true
    systemctl disable "$RUNNER_UNIT_NAME" 2>/dev/null || true

    echo "[runner-cutover] Restarting $WEB_UNIT_NAME (kesha-bot-vps, personal agy-acp-mux, and telegram-bot-api untouched)..."
    systemctl restart "$WEB_UNIT_NAME"
    systemctl is-active "$WEB_UNIT_NAME"
    rm -f "$LATEST_BACKUP_PTR"
    echo "[runner-cutover] Rollback complete: ORCHESTRA_RUNNER_BG_RUN=0, ORCHESTRA_RUNNER_RUNTIMES=\"\", $WEB_UNIT_NAME active."
}

apply_cutover() {
    require_root
    [[ -f "$RUNNER_UNIT_SRC" ]] || { echo "ERROR: missing $RUNNER_UNIT_SRC" >&2; exit 1; }

    if [[ ! -f "$LATEST_BACKUP_PTR" ]]; then
        backup_current_state
    else
        echo "[runner-cutover] Preserving existing pre-cutover backup at $(tr -d '\r\n' < "$LATEST_BACKUP_PTR")"
    fi
    rm -f "$DROPIN_DIR/35-runner-rollback-killmode.conf"

    echo "[runner-cutover] Installing $RUNNER_UNIT_DST..."
    install -m 0644 "$RUNNER_UNIT_SRC" "$RUNNER_UNIT_DST"
    systemctl daemon-reload
    systemctl enable "$RUNNER_UNIT_NAME"

    echo "[runner-cutover] Starting $RUNNER_UNIT_NAME and verifying $RUNNER_SOCK (0600, kesha:kesha)..."
    if ! systemctl start "$RUNNER_UNIT_NAME" || ! verify_runner_socket; then
        echo "[runner-cutover] ERROR: $RUNNER_UNIT_NAME failed startup/socket verification — aborting without touching orchestra/Kesha!" >&2
        journalctl -u "$RUNNER_UNIT_NAME" -n 30 --no-pager >&2 || true
        systemctl stop "$RUNNER_UNIT_NAME" 2>/dev/null || true
        systemctl disable "$RUNNER_UNIT_NAME" 2>/dev/null || true
        exit 1
    fi

    echo "[runner-cutover] Writing $RUNNER_DROPIN_DST (ORCHESTRA_RUNNER_BG_RUN=1, ORCHESTRA_RUNNER_RUNTIMES=codex,grok)..."
    mkdir -p "$DROPIN_DIR"
    cat > "$RUNNER_DROPIN_DST" <<EOF
# Managed by scripts/cutover_runner.sh --apply (Zero-Downtime Step 3, PR-3D)
# Preserves KillMode=process on orchestra.service until post-48h-soak --converge-killmode.
[Unit]
Wants=$RUNNER_UNIT_NAME
After=$RUNNER_UNIT_NAME

[Service]
Environment=ORCHESTRA_RUNNER_BG_RUN=1
Environment=ORCHESTRA_RUNNER_RUNTIMES=codex,grok
Environment=ORCHESTRA_RUNNER_SOCKET=$RUNNER_SOCK
EOF
    chmod 0644 "$RUNNER_DROPIN_DST"

    echo "[runner-cutover] Applying RAM re-budget to $WEB_UNIT_NAME (MemoryHigh=$WEB_NEW_MEM_HIGH MemoryMax=$WEB_NEW_MEM_MAX)..."
    systemctl set-property "$WEB_UNIT_NAME" "MemoryHigh=$WEB_NEW_MEM_HIGH" "MemoryMax=$WEB_NEW_MEM_MAX"
    systemctl daemon-reload

    echo "[runner-cutover] Restarting $WEB_UNIT_NAME (KillMode=process preserved; kesha-bot-vps, personal agy-acp-mux, telegram-bot-api untouched)..."
    if ! systemctl restart "$WEB_UNIT_NAME" || ! systemctl is-active --quiet "$WEB_UNIT_NAME"; then
        echo "[runner-cutover] ERROR: $WEB_UNIT_NAME failed after enabling 30-runner.conf — rolling back!" >&2
        journalctl -u "$WEB_UNIT_NAME" -n 30 --no-pager >&2 || true
        rollback
        exit 1
    fi

    echo "[runner-cutover] Phase 1 (--apply) SUCCESS!"
    echo "  $RUNNER_UNIT_NAME: $(systemctl is-active "$RUNNER_UNIT_NAME") (MainPID=$(systemctl show -p MainPID --value "$RUNNER_UNIT_NAME"))"
    echo "  socket:            $RUNNER_SOCK ($(stat -c '%a %U:%G' "$RUNNER_SOCK"))"
    echo "  $WEB_UNIT_NAME:    $(systemctl is-active "$WEB_UNIT_NAME") (MainPID=$(systemctl show -p MainPID --value "$WEB_UNIT_NAME"), KillMode=$(systemctl show -p KillMode --value "$WEB_UNIT_NAME"))"
    echo "  Next step: soak 48h, verify with '$0 --check-legacy-bg', then run 'sudo $0 --converge-killmode'."
}

converge_killmode() {
    require_root
    [[ -f "$WEB_UNIT_SRC" ]] || { echo "ERROR: missing $WEB_UNIT_SRC" >&2; exit 1; }
    [[ -f "$RUNNER_DROPIN_DST" ]] || {
        echo "ERROR: $RUNNER_DROPIN_DST is missing; run --apply and complete 48h soak first" >&2
        exit 1
    }

    if ! systemctl is-active --quiet "$RUNNER_UNIT_NAME" || ! verify_runner_socket; then
        echo "ERROR: $RUNNER_UNIT_NAME / $RUNNER_SOCK is not healthy; refusing KillMode=control-group convergence" >&2
        exit 1
    fi

    local live_env
    live_env="$(systemctl show -p Environment --value "$WEB_UNIT_NAME" 2>/dev/null || true)"
    if [[ "$live_env" != *"ORCHESTRA_RUNNER_BG_RUN=1"* ]]; then
        echo "ERROR: $WEB_UNIT_NAME does not have ORCHESTRA_RUNNER_BG_RUN=1 active in systemd environment; refusing convergence" >&2
        exit 1
    fi

    echo "[runner-cutover] Running mandatory --check-legacy-bg gate before KillMode=control-group convergence..."
    if ! check_legacy_bg; then
        echo "[runner-cutover] ABORTED: legacy bg_run rows/PIDs still present; KillMode=process left intact." >&2
        exit 1
    fi

    if [[ ! -f "$LATEST_BACKUP_PTR" ]]; then
        backup_current_state
    fi
    rm -f "$DROPIN_DIR/35-runner-rollback-killmode.conf"

    echo "[runner-cutover] Writing $CONVERGE_DROPIN_DST (KillMode=control-group, Delegate=no, MemoryHigh=$WEB_NEW_MEM_HIGH, MemoryMax=$WEB_NEW_MEM_MAX)..."
    mkdir -p "$DROPIN_DIR"
    cat > "$CONVERGE_DROPIN_DST" <<EOF
# Managed by scripts/cutover_runner.sh --converge-killmode (Zero-Downtime Step 3, PR-3D)
[Service]
KillMode=control-group
SendSIGKILL=yes
Delegate=no
MemoryHigh=$WEB_NEW_MEM_HIGH
MemoryMax=$WEB_NEW_MEM_MAX
EOF
    chmod 0644 "$CONVERGE_DROPIN_DST"

    echo "[runner-cutover] Reconciling $WEB_UNIT_DST from $WEB_UNIT_SRC..."
    install -m 0644 "$WEB_UNIT_SRC" "$WEB_UNIT_DST"
    systemctl set-property "$WEB_UNIT_NAME" "MemoryHigh=$WEB_NEW_MEM_HIGH" "MemoryMax=$WEB_NEW_MEM_MAX"
    systemctl daemon-reload

    if command -v systemd-analyze >/dev/null 2>&1; then
        systemd-analyze verify "$WEB_UNIT_DST" || true
    fi

    echo "[runner-cutover] Restarting $WEB_UNIT_NAME onto converged KillMode=control-group + Delegate=no..."
    if ! systemctl restart "$WEB_UNIT_NAME" || ! systemctl is-active --quiet "$WEB_UNIT_NAME"; then
        echo "[runner-cutover] ERROR: $WEB_UNIT_NAME failed after convergence — rolling back!" >&2
        journalctl -u "$WEB_UNIT_NAME" -n 30 --no-pager >&2 || true
        rollback
        exit 1
    fi

    echo "[runner-cutover] Convergence SUCCESS!"
    echo "  $WEB_UNIT_NAME: $(systemctl is-active "$WEB_UNIT_NAME") (KillMode=$(systemctl show -p KillMode --value "$WEB_UNIT_NAME"), Delegate=$(systemctl show -p Delegate --value "$WEB_UNIT_NAME"), MemoryHigh=$(systemctl show -p MemoryHigh --value "$WEB_UNIT_NAME"), MemoryMax=$(systemctl show -p MemoryMax --value "$WEB_UNIT_NAME"))"
    echo "  $RUNNER_UNIT_NAME: $(systemctl is-active "$RUNNER_UNIT_NAME") (MainPID=$(systemctl show -p MainPID --value "$RUNNER_UNIT_NAME"))"
    echo ""
    echo "[runner-cutover] Operator Post-Convergence Checklist:"
    echo "  1. Verify direct local HTTP health: curl -fsSI http://127.0.0.1:8888/static/css/style.css"
    echo "  2. Install/verify 95-startup-rollback.conf (V-1383):"
    echo "       sudo install -D -m 0755 $REPO/scripts/startup_rollback.py /usr/local/libexec/orchestra-startup-rollback.py"
    echo "       sudo install -D -m 0644 $ROLLBACK_DROPIN_SRC $ROLLBACK_DROPIN_DST"
    echo "       sudo systemd-analyze verify orchestra.service && sudo systemctl daemon-reload"
    echo "  3. Refresh refs/tags/last-known-good on the verified clean commit:"
    echo "       git -C $REPO tag -f last-known-good HEAD"
}

case "$MODE" in
    --dry-run)
        print_plan
        ;;
    --check-legacy-bg)
        check_legacy_bg
        ;;
    --apply)
        apply_cutover
        ;;
    --converge-killmode)
        converge_killmode
        ;;
    --rollback)
        rollback
        ;;
    *)
        usage
        exit 2
        ;;
esac
