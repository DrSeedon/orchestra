#!/usr/bin/env bash
# Zero-Downtime Step 2 (PR-2D) cutover & rollback for dedicated `agy-hub-mux.service`
# (Hub Gemini orchestrators `hub-gemini-4-neon` / `hub-gemini-4-hydrogen`).
#
# Usage:
#   ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_hub_acp_mux.sh --dry-run
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_hub_acp_mux.sh --apply
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_hub_acp_mux.sh --rollback
#
# Safety guarantees:
#   - Leaves `kesha-bot-vps.service`, personal `agy-acp-mux.service`, and
#     `telegram-bot-api` 100% untouched (never stopped, restarted, or re-budgeted).
#   - Re-budgets `orchestra.service` RAM (`14G -> 11G` MemoryHigh, `13G` MemoryMax)
#     via `systemctl set-property` to offset `agy-hub-mux.service` (`3G / 4G`).
#   - Instant rollback via `ORCHESTRA_HUB_ACP_MUX=0` (removing drop-in + stopping
#     `agy-hub-mux.service`).
set -euo pipefail

REPO="${ORCHESTRA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SERVICE_USER="${ORCHESTRA_USER:-${SUDO_USER:-$(id -un)}}"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6 2>/dev/null || echo "$HOME")"
UNIT_NAME="agy-hub-mux.service"
UNIT_SRC="$REPO/deploy/$UNIT_NAME"
UNIT_DST="/etc/systemd/system/$UNIT_NAME"
DROPIN_DIR="/etc/systemd/system/orchestra.service.d"
DROPIN_DST="$DROPIN_DIR/25-hub-acp-mux.conf"
RELAY_HOME="${T3_VPS_ROOT:-$SERVICE_HOME/.local/share/t3-vps}/antigravity-home"
RELAY_SOCK="$RELAY_HOME/.acp-mux.sock"
SOURCE_DB="${ORCHESTRA_SOURCE_DB:-$REPO/data/orchestra.db}"
TARGET_DB="$RELAY_HOME/.acp-mux-state.db"
BUDGET_BACKUP="/etc/systemd/system/orchestra.service.d/.pre-hub-mux-ram.env"

ORCH_NEW_MEM_HIGH="11G"
ORCH_NEW_MEM_MAX="13G"
ORCH_DEFAULT_ROLLBACK_HIGH="13.9G"
ORCH_DEFAULT_ROLLBACK_MAX="14G"

MODE="${1:-}"
NO_RESTART=0
if [[ "${2:-}" == "--no-restart" ]]; then
    NO_RESTART=1
fi

require_root() {
    if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
        echo "ERROR: $MODE requires sudo (root)" >&2
        exit 1
    fi
}

print_plan() {
    cat <<EOF
[dry-run] Zero-Downtime PR-2D cutover plan (agy-hub-mux.service)
  Unit source:        $UNIT_SRC
  Unit destination:   $UNIT_DST
  Orchestra drop-in:  $DROPIN_DST (ORCHESTRA_HUB_ACP_MUX=1)
  Relay home:         $RELAY_HOME (mode 0700, owner kesha)
  Relay mux socket:   $RELAY_SOCK
  Source DB (ro):     $SOURCE_DB
  Private state DB:   $TARGET_DB

  RAM re-budget (via systemctl set-property):
    orchestra.service:        14G -> MemoryHigh=$ORCH_NEW_MEM_HIGH MemoryMax=$ORCH_NEW_MEM_MAX
    agy-hub-mux.service:      MemoryHigh=3G MemoryMax=4G OOMScoreAdjust=900
    agy-acp-mux.service:      UNTOUCHED (personal/Kesha 512M/768M)
    kesha-bot-vps.service:    UNTOUCHED
    telegram-bot-api.service: UNTOUCHED

  Apply steps:
    1. Verify $UNIT_SRC, $RELAY_HOME (0700), $SOURCE_DB, and orchestra-hub-tunnel.service active.
    2. Migrate relay-scoped acp_profile_epochs, acp_session_bindings, and acp_mcp_credentials read-only from $SOURCE_DB into $TARGET_DB (verified readback >= source counts) before starting $UNIT_NAME.
    3. Install $UNIT_DST (0644) and record current orchestra.service RAM limits in $BUDGET_BACKUP.
    4. systemctl set-property orchestra.service MemoryHigh=$ORCH_NEW_MEM_HIGH MemoryMax=$ORCH_NEW_MEM_MAX
    5. systemctl daemon-reload && systemctl enable --now $UNIT_NAME (cold start, flag still 0)
    6. Verify $UNIT_NAME active and Unix socket $RELAY_SOCK listening.
    7. Write $DROPIN_DST (Wants=$UNIT_NAME, After=$UNIT_NAME, ORCHESTRA_HUB_ACP_MUX=1).
    8. systemctl daemon-reload && systemctl restart orchestra.service (skipped with --no-restart; soft-drain via API preferred when live).

  Instant rollback (--rollback):
    1. Remove $DROPIN_DST (instant rollback to ORCHESTRA_HUB_ACP_MUX=0).
    2. Restore orchestra.service MemoryHigh/MemoryMax from $BUDGET_BACKUP (or $ORCH_DEFAULT_ROLLBACK_HIGH / $ORCH_DEFAULT_ROLLBACK_MAX).
    3. systemctl daemon-reload && systemctl disable --now $UNIT_NAME
    4. systemctl restart orchestra.service (0 Kesha / personal agy-acp-mux impact).
EOF
}

rollback() {
    require_root
    echo "[hub-mux] Rolling back Hub Gemini to direct mode (ORCHESTRA_HUB_ACP_MUX=0)..."
    rm -f "$DROPIN_DST"

    local restore_high="$ORCH_DEFAULT_ROLLBACK_HIGH"
    local restore_max="$ORCH_DEFAULT_ROLLBACK_MAX"
    if [[ -f "$BUDGET_BACKUP" ]]; then
        # shellcheck disable=SC1090
        source "$BUDGET_BACKUP" || true
        restore_high="${PREV_MEMORY_HIGH:-$restore_high}"
        restore_max="${PREV_MEMORY_MAX:-$restore_max}"
    fi
    systemctl set-property orchestra.service "MemoryHigh=$restore_high" "MemoryMax=$restore_max" || true
    rm -f "$BUDGET_BACKUP"

    systemctl daemon-reload
    systemctl stop "$UNIT_NAME" 2>/dev/null || true
    systemctl disable "$UNIT_NAME" 2>/dev/null || true
    systemctl restart orchestra.service
    systemctl is-active orchestra.service
    echo "[hub-mux] Rollback complete: ORCHESTRA_HUB_ACP_MUX=0, orchestra.service active (Kesha & personal agy-acp-mux untouched)."
}

apply_cutover() {
    require_root
    [[ -f "$UNIT_SRC" ]] || { echo "ERROR: missing $UNIT_SRC" >&2; exit 1; }
    [[ -d "$RELAY_HOME" ]] || { echo "ERROR: missing relay home $RELAY_HOME" >&2; exit 1; }

    local mode
    mode="$(stat -c '%a' "$RELAY_HOME")"
    if [[ "$mode" != "700" ]]; then
        echo "ERROR: $RELAY_HOME must have mode 700 (found $mode)" >&2
        exit 1
    fi
    if ! systemctl is-active --quiet orchestra-hub-tunnel.service; then
        echo "ERROR: orchestra-hub-tunnel.service is not active; refusing hub-relay cutover" >&2
        exit 1
    fi

    echo "[hub-mux] Stopping $UNIT_NAME if active before migrating relay ACP state..."
    systemctl stop "$UNIT_NAME" 2>/dev/null || true

    echo "[hub-mux] Migrating relay ACP state (read-only from $SOURCE_DB -> $TARGET_DB)..."
    local mig_out
    if command -v runuser >/dev/null 2>&1; then
        mig_out="$(runuser -u kesha -- env PYTHONPATH="$REPO" "$REPO/.venv/bin/python" -m app.acp_mux_policy \
            --migrate-relay-state \
            --source-db "$SOURCE_DB" \
            --target-db "$TARGET_DB" \
            --relay-home "$RELAY_HOME")"
    else
        mig_out="$(sudo -u kesha env PYTHONPATH="$REPO" "$REPO/.venv/bin/python" -m app.acp_mux_policy \
            --migrate-relay-state \
            --source-db "$SOURCE_DB" \
            --target-db "$TARGET_DB" \
            --relay-home "$RELAY_HOME")"
    fi
    echo "[hub-mux] Migration verified: $mig_out"

    echo "[hub-mux] Installing $UNIT_DST..."
    install -m 0644 "$UNIT_SRC" "$UNIT_DST"
    mkdir -p "$DROPIN_DIR"

    if [[ ! -f "$BUDGET_BACKUP" ]]; then
        local cur_high cur_max
        cur_high="$(systemctl show -p MemoryHigh --value orchestra.service || true)"
        cur_max="$(systemctl show -p MemoryMax --value orchestra.service || true)"
        cat > "$BUDGET_BACKUP" <<EOF
PREV_MEMORY_HIGH=${cur_high:-$ORCH_DEFAULT_ROLLBACK_HIGH}
PREV_MEMORY_MAX=${cur_max:-$ORCH_DEFAULT_ROLLBACK_MAX}
EOF
        chmod 0600 "$BUDGET_BACKUP"
    fi

    echo "[hub-mux] Re-budgeting orchestra.service RAM (14G -> $ORCH_NEW_MEM_HIGH / $ORCH_NEW_MEM_MAX)..."
    systemctl set-property orchestra.service "MemoryHigh=$ORCH_NEW_MEM_HIGH" "MemoryMax=$ORCH_NEW_MEM_MAX"

    echo "[hub-mux] Cold-starting $UNIT_NAME (ORCHESTRA_HUB_ACP_MUX still 0)..."
    systemctl daemon-reload
    systemctl enable "$UNIT_NAME"
    if ! systemctl start "$UNIT_NAME" || ! systemctl is-active --quiet "$UNIT_NAME"; then
        echo "[hub-mux] ERROR: $UNIT_NAME failed cold start — rolling back without touching orchestra/Kesha!" >&2
        journalctl -u "$UNIT_NAME" -n 25 --no-pager >&2 || true
        systemctl disable "$UNIT_NAME" 2>/dev/null || true
        rm -f "$DROPIN_DST"
        exit 1
    fi
    if [[ ! -S "$RELAY_SOCK" ]]; then
        echo "[hub-mux] ERROR: expected socket $RELAY_SOCK not found after $UNIT_NAME start!" >&2
        systemctl stop "$UNIT_NAME" 2>/dev/null || true
        systemctl disable "$UNIT_NAME" 2>/dev/null || true
        exit 1
    fi

    echo "[hub-mux] Enabling ORCHESTRA_HUB_ACP_MUX=1 via $DROPIN_DST..."
    cat > "$DROPIN_DST" <<EOF
[Unit]
Wants=$UNIT_NAME
After=$UNIT_NAME

[Service]
Environment=ORCHESTRA_HUB_ACP_MUX=1
EOF
    chmod 0644 "$DROPIN_DST"
    systemctl daemon-reload

    if [[ "$NO_RESTART" -eq 1 ]]; then
        echo "[hub-mux] --no-restart set: skipping systemctl restart orchestra.service (run SOFT_DRAIN restart via API)."
    else
        echo "[hub-mux] Restarting orchestra.service (personal agy-acp-mux & kesha-bot-vps untouched)..."
        if ! systemctl restart orchestra.service || ! systemctl is-active --quiet orchestra.service; then
            echo "[hub-mux] ERROR: orchestra.service failed after enabling ORCHESTRA_HUB_ACP_MUX=1 — rolling back!" >&2
            journalctl -u orchestra.service -n 25 --no-pager >&2 || true
            rollback
            exit 1
        fi
    fi

    echo "[hub-mux] SUCCESS!"
    echo "  $UNIT_NAME: $(systemctl is-active "$UNIT_NAME") (MainPID=$(systemctl show -p MainPID --value "$UNIT_NAME"))"
    echo "  orchestra.service: $(systemctl is-active orchestra.service) (MainPID=$(systemctl show -p MainPID --value orchestra.service))"
    echo "  socket: $RELAY_SOCK"
}

case "$MODE" in
    --dry-run)
        print_plan
        ;;
    --apply)
        apply_cutover
        ;;
    --rollback)
        rollback
        ;;
    *)
        echo "Usage: $0 --dry-run | --apply | --rollback" >&2
        exit 2
        ;;
esac
