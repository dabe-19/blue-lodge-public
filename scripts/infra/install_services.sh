#!/usr/bin/env bash
# =============================================================================
# Blue Lodge — Persistent systemd --user Service Installer
# =============================================================================
# Installs and enables persistent user systemd units so George's core services
# survive WSL2 / Linux server reboots cleanly (requires `loginctl enable-linger`).
#
# Usage:
#   ./scripts/infra/install_services.sh --all
#   ./scripts/infra/install_services.sh --web --master-listener [--remote-tunnel]
#   ./scripts/infra/install_services.sh --status
#   ./scripts/infra/install_services.sh --dry-run --all
#
# Notes:
#   - On K3s deployments (e.g. Hiram), systemd is NOT used inside pods; instead,
#     `george-web` automatically supervises event_bus, cron, swarm_daemon, and
#     swarm_start_master_listener inside the `deploy/george-web` container.
#   - Zero IPs/secrets are hardcoded in unit files: `george-remote-tunnel.service`
#     reads `.george/configs/remote.conf` dynamically via `remote_tunnel_exec_foreground`.
# =============================================================================
set -euo pipefail

LODGE_DIR="${LODGE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
GEORGE_DIR="${GEORGE_DIR:-${LODGE_DIR}/.george}"
SYSTEMD_USER_DIR="${SYSTEMD_USER_DIR:-${HOME}/.config/systemd/user}"

DO_WEB=0
DO_MASTER=0
DO_TUNNEL=0
DO_STATUS=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: install_services.sh [OPTIONS]
  --web              Install & enable george-web.service
  --master-listener  Install & enable george-master-listener.service
  --remote-tunnel    Install & enable george-remote-tunnel.service (requires .george/configs/remote.conf)
  --all              Install & enable --web, --master-listener, and (if configured) --remote-tunnel
  --status           Show enabled/active state of George user systemd services & linger
  --dry-run          Print generated unit files without writing or touching systemd
  -h, --help         Show this help
EOF
}

if [ $# -eq 0 ]; then
    usage
    exit 0
fi

while [ $# -gt 0 ]; do
    case "$1" in
        --web) DO_WEB=1 ;;
        --master-listener) DO_MASTER=1 ;;
        --remote-tunnel) DO_TUNNEL=1 ;;
        --all)
            DO_WEB=1
            DO_MASTER=1
            if [ -f "${GEORGE_DIR}/configs/remote.conf" ] || [ -f "${GEORGE_DIR}/remote.conf" ]; then
                DO_TUNNEL=1
            fi
            ;;
        --status) DO_STATUS=1 ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

_show_status() {
    echo "=== Blue Lodge systemd --user Persistence Status ==="
    if command -v loginctl >/dev/null 2>&1; then
        loginctl show-user "${USER:-$(id -un)}" -p Linger 2>/dev/null || true
    fi
    for svc in george-web.service george-master-listener.service george-remote-tunnel.service george-sdr-ingest.service; do
        local f="${SYSTEMD_USER_DIR}/${svc}"
        local persisted="missing"
        [ -f "$f" ] && persisted="persistent"
        local en="n/a" act="n/a"
        if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
            en=$(systemctl --user is-enabled "$svc" 2>/dev/null || echo "disabled")
            act=$(systemctl --user is-active "$svc" 2>/dev/null || echo "inactive")
        fi
        printf "  %-32s | file=%-10s | enabled=%-10s | active=%s\n" "$svc" "$persisted" "$en" "$act"
    done
}

if [ "$DO_STATUS" -eq 1 ]; then
    _show_status
    exit 0
fi

_install_unit() {
    local name="$1"
    local content="$2"
    local dest="${SYSTEMD_USER_DIR}/${name}"
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "=== [DRY-RUN] ${dest} ==="
        printf '%s\n' "$content"
        return 0
    fi
    mkdir -p "$SYSTEMD_USER_DIR"
    printf '%s\n' "$content" > "$dest"
    chmod 0644 "$dest"
    echo "[ok] Wrote ${dest}"
}

UNITS_INSTALLED=()

if [ "$DO_WEB" -eq 1 ]; then
    WEB_UNIT="[Unit]
Description=George Web Service & Task Daemon
After=docker.service network.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${LODGE_DIR}
ExecStart=${LODGE_DIR}/web/target/release/george-web
Environment=\"PATH=/usr/lib/wsl/lib:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\"
Environment=\"GEORGE_WEB_BIND=0.0.0.0\"
Restart=always
RestartSec=3
TimeoutStopSec=5
KillMode=process

[Install]
WantedBy=default.target"
    _install_unit "george-web.service" "$WEB_UNIT"
    UNITS_INSTALLED+=("george-web.service")
fi

if [ "$DO_MASTER" -eq 1 ]; then
    MASTER_UNIT="[Unit]
Description=George Swarm Master Inbox Listener (MQTT george/master/inbox)
After=docker.service network.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${LODGE_DIR}
Environment=\"LODGE_DIR=${LODGE_DIR}\"
Environment=\"GEORGE_DIR=${GEORGE_DIR}\"
Environment=\"PATH=${LODGE_DIR}/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\"
ExecStart=/usr/bin/bash -c 'source \"\${LODGE_DIR}/lib/agents/swarm.sh\" && _swarm_master_listener_loop'
Restart=always
RestartSec=3

[Install]
WantedBy=default.target"
    _install_unit "george-master-listener.service" "$MASTER_UNIT"
    UNITS_INSTALLED+=("george-master-listener.service")
fi

if [ "$DO_TUNNEL" -eq 1 ]; then
    if [ ! -f "${GEORGE_DIR}/configs/remote.conf" ] && [ ! -f "${GEORGE_DIR}/remote.conf" ]; then
        echo "[skip] george-remote-tunnel.service: no ${GEORGE_DIR}/configs/remote.conf found" >&2
    else
        TUNNEL_UNIT="[Unit]
Description=George Persistent Remote Inference & Reverse Swarm SSH Tunnel
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${LODGE_DIR}
Environment=\"LODGE_DIR=${LODGE_DIR}\"
Environment=\"GEORGE_DIR=${GEORGE_DIR}\"
ExecStart=/usr/bin/bash -c 'source \"\${LODGE_DIR}/lib/sys/remote.sh\" && remote_tunnel_exec_foreground'
Restart=always
RestartSec=5

[Install]
WantedBy=default.target"
        _install_unit "george-remote-tunnel.service" "$TUNNEL_UNIT"
        UNITS_INSTALLED+=("george-remote-tunnel.service")
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    exit 0
fi

if [ "${#UNITS_INSTALLED[@]}" -gt 0 ] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    # Stop any prior transient runtime units and remove stale transient unit files so systemd binds to the persistent unit files cleanly
    _rt_dir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/systemd/transient"
    for u in "${UNITS_INSTALLED[@]}"; do
        if [ "$u" != "george-web.service" ]; then
            if systemctl --user show -p Transient --value "$u" 2>/dev/null | grep -qx "yes"; then
                systemctl --user stop "$u" 2>/dev/null || true
                systemctl --user reset-failed "$u" 2>/dev/null || true
                rm -f "${_rt_dir}/${u}" "${_rt_dir}/${u}.d/"* 2>/dev/null || true
                rmdir "${_rt_dir}/${u}.d" 2>/dev/null || true
            fi
        fi
    done
    systemctl --user daemon-reload
    for u in "${UNITS_INSTALLED[@]}"; do
        systemctl --user enable "$u" >/dev/null 2>&1 || true
        if ! systemctl --user is-active --quiet "$u" 2>/dev/null; then
            systemctl --user start "$u"
        fi
        echo "[ok] Enabled & active: ${u}"
    done
    if command -v loginctl >/dev/null 2>&1; then
        linger=$(loginctl show-user "${USER:-$(id -un)}" -p Linger --value 2>/dev/null || echo "")
        if [ "$linger" != "yes" ]; then
            echo "[warn] loginctl Linger is '${linger:-no}'. Run: sudo loginctl enable-linger ${USER:-$(id -un)}"
        fi
    fi
fi

_show_status
