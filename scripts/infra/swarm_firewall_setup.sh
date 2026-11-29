#!/bin/bash
# Blue Lodge Sovereign Swarm — Cross-Platform Firewall Audit & Generator
# Supports custom ports (SWARM_MTLS_PORT, PORT), Windows 11 WSL2 Mirrored
# (Hyper-V + Defender Firewall), native Linux (ufw / firewalld), and optional
# LAN subnet CIDR restriction. Never runs silent privilege escalation.
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# Load optional .env overrides if present
if [ -f "$LODGE_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "$LODGE_DIR/.env" 2>/dev/null || true
    set +a
fi

MTLS_PORT="${SWARM_MTLS_PORT:-8883}"
WEB_PORT="${PORT:-${LODGE_WEB_PORT:-3000}}"
WIN_PROFILE="Private"
SUBNET_CIDR=""
MODE="check"
OUT_FILE=""

usage() {
    cat <<'EOF'
Blue Lodge Swarm Firewall Helper

Usage:
  bash scripts/infra/swarm_firewall_setup.sh [options]

Options:
  --check                  Check listening sockets & active firewall rules (default)
  --print-ps1              Print an Elevated PowerShell script for Windows 11 WSL2 Mirrored
  --print-remove-ps1       Print an Elevated PowerShell script to REMOVE Blue Lodge rules
  --write-ps1 <file.ps1>   Write the Elevated PowerShell script to disk for review/execution
  --print-linux            Print ufw / firewalld commands for native Linux hosts
  --mtls-port <port>       Custom mTLS MQTT broker port (default: $SWARM_MTLS_PORT or 8883)
  --web-port <port>        Custom george-web / CSR enroll port (default: $PORT or 3000)
  --profile <Private|Any>  Windows Firewall profile scope (default: Private)
  --subnet <CIDR>          Optional LAN subnet allowlist (e.g. 192.168.1.0/24)
  -h, --help               Show this help

Examples:
  bash scripts/infra/swarm_firewall_setup.sh --check
  bash scripts/infra/swarm_firewall_setup.sh --mtls-port 18883 --web-port 3443 --print-ps1
  bash scripts/infra/swarm_firewall_setup.sh --subnet 192.168.1.0/24 --print-linux
EOF
}

validate_port() {
    local p="$1" name="$2"
    if ! [[ "$p" =~ ^[0-9]+$ ]] || [ "$p" -lt 1 ] || [ "$p" -gt 65535 ]; then
        echo "ERROR: Invalid $name port '$p' (must be 1..65535)" >&2
        exit 1
    fi
}

while [ $# -gt 0 ]; do
    case "$1" in
        --check) MODE="check" ;;
        --print-ps1) MODE="print-ps1" ;;
        --print-remove-ps1) MODE="print-remove-ps1" ;;
        --write-ps1) MODE="write-ps1"; OUT_FILE="${2:-}"; shift ;;
        --print-linux) MODE="print-linux" ;;
        --mtls-port) MTLS_PORT="${2:-}"; shift ;;
        --web-port) WEB_PORT="${2:-}"; shift ;;
        --profile) WIN_PROFILE="${2:-Private}"; shift ;;
        --subnet) SUBNET_CIDR="${2:-}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
    esac
    shift
done

validate_port "$MTLS_PORT" "mTLS"
validate_port "$WEB_PORT" "web"
if [ -n "$SUBNET_CIDR" ] && ! [[ "$SUBNET_CIDR" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}$ ]]; then
    echo "ERROR: Invalid --subnet CIDR '$SUBNET_CIDR' (expected e.g. 192.168.1.0/24)" >&2
    exit 1
fi
case "$WIN_PROFILE" in
    Private|Domain|Public|Any) ;;
    *) echo "ERROR: --profile must be Private, Domain, Public, or Any" >&2; exit 1 ;;
esac

emit_ps1() {
    local remote_hv=""
    local remote_df=""
    if [ -n "$SUBNET_CIDR" ]; then
        remote_hv=" -RemoteAddresses \"$SUBNET_CIDR\""
        remote_df=" -RemoteAddress \"$SUBNET_CIDR\""
    fi
    cat <<EOF
# Blue Lodge Sovereign Swarm — Windows 11 Firewall Setup (WSL2 Mirrored + Defender)
# Run inside an Elevated (Administrator) PowerShell window.
# Ports: mTLS MQTT TCP/${MTLS_PORT}, Web/CSR Enroll TCP/${WEB_PORT} | Profile: ${WIN_PROFILE}
# Note: Plaintext MQTT 1883 is NEVER opened on LAN (loopback-only).

\$ErrorActionPreference = "Stop"
\$wslVmId = "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}"

Write-Host "1. Verifying Wi-Fi / Ethernet network profile..." -ForegroundColor Cyan
Get-NetConnectionProfile | Select-Object Name, InterfaceAlias, NetworkCategory | Format-Table -AutoSize
Write-Host "   (If your home LAN shows 'Public', run: Set-NetConnectionProfile -InterfaceAlias '<Name>' -NetworkCategory Private)" -ForegroundColor Yellow

Write-Host "2. Configuring Hyper-V Firewall (required for WSL2 Mirrored Networking)..." -ForegroundColor Cyan
Remove-NetFirewallHyperVRule -Name "BlueLodge-Swarm-mTLS-${MTLS_PORT}" -ErrorAction SilentlyContinue
Remove-NetFirewallHyperVRule -Name "BlueLodge-Web-Enroll-${WEB_PORT}" -ErrorAction SilentlyContinue

New-NetFirewallHyperVRule -Name "BlueLodge-Swarm-mTLS-${MTLS_PORT}" \`
  -DisplayName "Blue Lodge Swarm mTLS MQTT (${MTLS_PORT})" \`
  -Direction Inbound -VMCreatorId \$wslVmId -Protocol TCP -LocalPorts ${MTLS_PORT} \`
  -Action Allow -Profile ${WIN_PROFILE}${remote_hv}

New-NetFirewallHyperVRule -Name "BlueLodge-Web-Enroll-${WEB_PORT}" \`
  -DisplayName "Blue Lodge Web & CSR Enroll (${WEB_PORT})" \`
  -Direction Inbound -VMCreatorId \$wslVmId -Protocol TCP -LocalPorts ${WEB_PORT} \`
  -Action Allow -Profile ${WIN_PROFILE}${remote_hv}

Write-Host "3. Configuring Windows Defender Firewall inbound rules..." -ForegroundColor Cyan
Remove-NetFirewallRule -DisplayName "Blue Lodge Swarm mTLS MQTT (${MTLS_PORT})" -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName "Blue Lodge Web & CSR Enroll (${WEB_PORT})" -ErrorAction SilentlyContinue

New-NetFirewallRule -DisplayName "Blue Lodge Swarm mTLS MQTT (${MTLS_PORT})" \`
  -Direction Inbound -Protocol TCP -LocalPort ${MTLS_PORT} \`
  -Action Allow -Profile ${WIN_PROFILE}${remote_df}

New-NetFirewallRule -DisplayName "Blue Lodge Web & CSR Enroll (${WEB_PORT})" \`
  -Direction Inbound -Protocol TCP -LocalPort ${WEB_PORT} \`
  -Action Allow -Profile ${WIN_PROFILE}${remote_df}

Write-Host "Done! Allowed TCP/${MTLS_PORT} (mTLS MQTT) and TCP/${WEB_PORT} (CSR Enroll) on ${WIN_PROFILE}." -ForegroundColor Green
EOF
}

emit_remove_ps1() {
    cat <<EOF
# Blue Lodge Sovereign Swarm — Remove Windows 11 Firewall Rules (Elevated PowerShell)
Remove-NetFirewallHyperVRule -Name "BlueLodge-Swarm-mTLS-${MTLS_PORT}" -ErrorAction SilentlyContinue
Remove-NetFirewallHyperVRule -Name "BlueLodge-Web-Enroll-${WEB_PORT}" -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName "Blue Lodge Swarm mTLS MQTT (${MTLS_PORT})" -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName "Blue Lodge Web & CSR Enroll (${WEB_PORT})" -ErrorAction SilentlyContinue
Write-Host "Removed Blue Lodge firewall rules for TCP/${MTLS_PORT} and TCP/${WEB_PORT}." -ForegroundColor Yellow
EOF
}

emit_linux() {
    local from_ufw=""
    local from_fwd=""
    if [ -n "$SUBNET_CIDR" ]; then
        from_ufw="from ${SUBNET_CIDR} to any "
        from_fwd="source address=\"${SUBNET_CIDR}\" "
    fi
    cat <<EOF
# ── Option 1: Ubuntu / Debian (ufw) ─────────────────────────────────────────
sudo ufw allow ${from_ufw}port ${MTLS_PORT} proto tcp comment 'Blue Lodge Swarm mTLS MQTT'
sudo ufw allow ${from_ufw}port ${WEB_PORT} proto tcp comment 'Blue Lodge Web & CSR Enroll'
sudo ufw status numbered

# ── Option 2: Fedora / RHEL / Rocky (firewalld) ─────────────────────────────
EOF
    if [ -n "$SUBNET_CIDR" ]; then
        cat <<EOF
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" ${from_fwd}port port="${MTLS_PORT}" protocol="tcp" accept'
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" ${from_fwd}port port="${WEB_PORT}" protocol="tcp" accept'
EOF
    else
        cat <<EOF
sudo firewall-cmd --permanent --add-port=${MTLS_PORT}/tcp
sudo firewall-cmd --permanent --add-port=${WEB_PORT}/tcp
EOF
    fi
    echo "sudo firewall-cmd --reload && sudo firewall-cmd --list-all"
}

run_check() {
    echo "=== Blue Lodge Swarm Firewall & Socket Audit ==="
    echo "Configured ports: mTLS MQTT = TCP/${MTLS_PORT} | Web/CSR Enroll = TCP/${WEB_PORT}"
    echo ""
    echo "1. Local Listening Sockets:"
    ss -tlnp 2>/dev/null | grep -E ":(1883|${MTLS_PORT}|${WEB_PORT})\b" || echo "   (none detected on 1883, ${MTLS_PORT}, or ${WEB_PORT})"
    if ss -tlnp 2>/dev/null | grep -qE "0\.0\.0\.0:1883\b"; then
        echo "   [WARN] Plaintext :1883 is listening on 0.0.0.0 — bind to 127.0.0.1 in docker-compose.yml!"
    fi
    echo ""

    if grep -qi microsoft /proc/version 2>/dev/null; then
        echo "2. Environment: WSL2 on Windows Host"
        if command -v netsh.exe >/dev/null 2>&1; then
            echo "   Windows Defender Firewall profiles:"
            timeout 5 netsh.exe advfirewall show allprofiles state </dev/null 2>/dev/null | tr -d '\r' | grep -E "Profile Settings|State" | sed 's/^/     /' || true
            echo "   Matching Windows Defender Inbound Rules (${MTLS_PORT} / ${WEB_PORT}):"
            local hits
            hits=$(timeout 8 netsh.exe advfirewall firewall show rule name=all dir=in </dev/null 2>/dev/null | tr -d '\r' | awk -v mp="$MTLS_PORT" -v wp="$WEB_PORT" '
                /^Rule Name:/ { if (hit) print "     " name " | " action " | " prof " | " port; name=$0; action=""; prof=""; port=""; hit=0; next }
                /^Action:/ { action=$0 }
                /^Profiles:/ { prof=$0 }
                /^LocalPort:/ { port=$0; if ($0 ~ ("(^|[^0-9])(" mp "|" wp ")([^0-9]|$)")) hit=1 }
                END { if (hit) print "     " name " | " action " | " prof " | " port }
            ' || true)
            if [ -n "$hits" ]; then
                printf '%s\n' "$hits"
            else
                echo "     (none found — run with --print-ps1 and execute in Admin PowerShell)"
            fi
        fi
        echo ""
        echo "   Tip: WSL2 Mirrored Networking ALSO uses Hyper-V Firewall rules (visible only in Admin PowerShell):"
        echo "     Get-NetFirewallHyperVRule -Direction Inbound | Where-Object { \$_.LocalPorts -match \"${MTLS_PORT}|${WEB_PORT}\" }"
    elif command -v ufw >/dev/null 2>&1; then
        echo "2. Environment: Native Linux (ufw)"
        ufw status 2>/dev/null || echo "   Run 'sudo ufw status' to inspect rules."
    elif command -v firewall-cmd >/dev/null 2>&1; then
        echo "2. Environment: Native Linux (firewalld)"
        firewall-cmd --list-ports 2>/dev/null || echo "   Run 'sudo firewall-cmd --list-all' to inspect rules."
    else
        echo "2. Environment: Generic Linux (no ufw/firewalld detected)"
    fi
}

case "$MODE" in
    check) run_check ;;
    print-ps1) emit_ps1 ;;
    print-remove-ps1) emit_remove_ps1 ;;
    write-ps1)
        [ -z "$OUT_FILE" ] && { echo "ERROR: --write-ps1 requires a file path" >&2; exit 1; }
        emit_ps1 > "$OUT_FILE"
        echo "Wrote Elevated PowerShell firewall script to: $OUT_FILE"
        ;;
    print-linux) emit_linux ;;
esac
