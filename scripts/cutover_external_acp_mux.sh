#!/usr/bin/env bash
# Atomic cutover / rollback between embedded ACP mux (flag=0) and standalone agy-acp-mux.service (flag=1).
# Run with sudo on the VPS:
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_external_acp_mux.sh --enable
#   sudo ${ORCHESTRA_ROOT:-$HOME/orchestra}/scripts/cutover_external_acp_mux.sh --rollback
set -euo pipefail

REPO="${ORCHESTRA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
UNIT_SRC="$REPO/deploy/agy-acp-mux.service"
UNIT_DST="/etc/systemd/system/agy-acp-mux.service"
DROPIN_DIR="/etc/systemd/system/orchestra.service.d"
DROPIN_DST="$DROPIN_DIR/20-external-acp-mux.conf"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "ERROR: run with sudo" >&2
    exit 1
fi

MODE="${1:-}"

rollback() {
    echo "[cutover] Rolling back to embedded ACP mux (ORCHESTRA_EXTERNAL_ACP_MUX=0)..."
    rm -f "$DROPIN_DST"
    systemctl daemon-reload
    systemctl stop agy-acp-mux.service 2>/dev/null || true
    systemctl disable agy-acp-mux.service 2>/dev/null || true
    systemctl start orchestra.service
    systemctl is-active orchestra.service
    echo "[cutover] Rollback complete: orchestra.service active in embedded mode."
}

case "$MODE" in
    --enable)
        [[ -f "$UNIT_SRC" ]] || { echo "ERROR: missing $UNIT_SRC" >&2; exit 1; }
        echo "[cutover] Installing $UNIT_DST and $DROPIN_DST..."
        install -m 0644 "$UNIT_SRC" "$UNIT_DST"
        mkdir -p "$DROPIN_DIR"
        cat > "$DROPIN_DST" <<'EOF'
[Unit]
Wants=agy-acp-mux.service
After=agy-acp-mux.service

[Service]
Environment=ORCHESTRA_EXTERNAL_ACP_MUX=1
EOF
        chmod 0644 "$DROPIN_DST"
        systemctl daemon-reload
        systemctl enable agy-acp-mux.service

        echo "[cutover] Stopping orchestra.service to release ACP locks cleanly..."
        systemctl stop orchestra.service

        echo "[cutover] Starting standalone agy-acp-mux.service..."
        if ! systemctl start agy-acp-mux.service || ! systemctl is-active --quiet agy-acp-mux.service; then
            echo "[cutover] ERROR: agy-acp-mux.service failed to start — rolling back!" >&2
            journalctl -u agy-acp-mux.service -n 25 --no-pager >&2 || true
            rollback
            exit 1
        fi

        echo "[cutover] Starting orchestra.service in external ACP mux mode (ORCHESTRA_EXTERNAL_ACP_MUX=1)..."
        if ! systemctl start orchestra.service || ! systemctl is-active --quiet orchestra.service; then
            echo "[cutover] ERROR: orchestra.service failed to start — rolling back!" >&2
            journalctl -u orchestra.service -n 25 --no-pager >&2 || true
            rollback
            exit 1
        fi

        echo "[cutover] SUCCESS!"
        echo "  agy-acp-mux.service: $(systemctl is-active agy-acp-mux.service) (MainPID=$(systemctl show -p MainPID --value agy-acp-mux.service))"
        echo "  orchestra.service:   $(systemctl is-active orchestra.service) (MainPID=$(systemctl show -p MainPID --value orchestra.service))"
        ;;
    --rollback)
        rollback
        ;;
    *)
        echo "Usage: sudo $0 --enable | --rollback" >&2
        exit 2
        ;;
esac
