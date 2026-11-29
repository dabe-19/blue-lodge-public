#!/bin/bash
# Blue Lodge — Uninstaller
set -euo pipefail

# Detect install dir from this script's location
_SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LODGE_DIR="${LODGE_DIR:-$_SCRIPT_DIR}"

echo ""
echo " ⌂ Uninstalling Blue Lodge..."
echo ""

# Stop background daemons (Swarm, Cron, Tyler Canary, Web, Event Bus)
if [ -f "$LODGE_DIR/.george/swarm/daemon.pid" ]; then
    _spid=$(cat "$LODGE_DIR/.george/swarm/daemon.pid" 2>/dev/null || true)
    [ -n "$_spid" ] && kill "$_spid" 2>/dev/null || true
    rm -f "$LODGE_DIR/.george/swarm/daemon.pid"
fi
pkill -f "swarm_daemon.py serve" 2>/dev/null || true

if [ -f "$LODGE_DIR/.george/.cron.pid" ]; then
    _cpid=$(cat "$LODGE_DIR/.george/.cron.pid" 2>/dev/null || true)
    [ -n "$_cpid" ] && kill "$_cpid" 2>/dev/null || true
    rm -f "$LODGE_DIR/.george/.cron.pid"
fi
if [ -f "$LODGE_DIR/lib/tools/tyler_guardian.py" ] && command -v python3 &>/dev/null; then
    python3 "$LODGE_DIR/lib/tools/tyler_guardian.py" canary --action stop >/dev/null 2>&1 || true
fi
pkill -f "george-web" 2>/dev/null || true

if command -v systemctl &>/dev/null && systemctl --user list-unit-files george-event-router.service 2>/dev/null | grep -q george-event-router; then
    systemctl --user disable --now george-event-router.service 2>/dev/null || true
    rm -f "$HOME/.config/systemd/user/george-event-router.service"
    systemctl --user daemon-reload 2>/dev/null || true
    echo " ✓ Removed george-event-router systemd user service"
fi

# Optional: tear down Docker Compose sidecars (main + optional profiles & sub-stacks)
if command -v docker &>/dev/null && [ -f "$LODGE_DIR/docker-compose.yml" ]; then
    printf " Stop & remove Blue Lodge Docker Compose containers/networks? [y/N] "
    read -r ans
    if [[ "${ans,,}" == "y"* ]]; then
        (cd "$LODGE_DIR" && docker compose --profile forge --profile worker --profile web-container down 2>/dev/null || docker compose down 2>/dev/null || true)
        for _sub in deploy/cardano-node deploy/dolos deploy/sdr-lab; do
            [ -f "$LODGE_DIR/$_sub/docker-compose.yml" ] && (cd "$LODGE_DIR/$_sub" && docker compose down 2>/dev/null || true)
        done
        docker rm -f george-kali-tyler 2>/dev/null || true
        echo " ✓ Stopped Docker Compose stacks & sidecars"
    fi
fi

# Optional: tear down Kubernetes / k3s blue-lodge namespace
if command -v kubectl &>/dev/null && kubectl get namespace blue-lodge >/dev/null 2>&1; then
    printf " Delete Blue Lodge Kubernetes namespace 'blue-lodge' and builder pod? [y/N] "
    read -r ans
    if [[ "${ans,,}" == "y"* ]]; then
        kubectl -n blue-lodge delete pod george-image-builder --ignore-not-found >/dev/null 2>&1 || true
        kubectl delete namespace blue-lodge --ignore-not-found
        rm -rf "$LODGE_DIR/deploy/k8s/.rendered"
        echo " ✓ Removed Kubernetes namespace 'blue-lodge'"
    fi
fi

# Optional: remove Windows WSL keep-awake task (when running on WSL2)
if grep -qi microsoft /proc/version 2>/dev/null && [ -f "$LODGE_DIR/scripts/infra/wsl_keep_awake.sh" ]; then
    bash "$LODGE_DIR/scripts/infra/wsl_keep_awake.sh" uninstall-task 2>/dev/null || true
    echo " ℹ If you added Windows Firewall rules for Swarm, remove them via:"
    echo "   bash $LODGE_DIR/scripts/infra/swarm_firewall_setup.sh --print-remove-ps1"
fi

# Remove symlink
rm -f "$HOME/.local/bin/lodge"

# Remove model
if command -v ollama &>/dev/null; then
    ollama rm blue-lodge 2>/dev/null || true
    echo " ✓ Removed Ollama model"
fi

# Clean shell config
for rc in "$HOME/.zshrc" "$HOME/.bashrc"; do
    if [ -f "$rc" ]; then
        sed -i '/# ── Blue Lodge/,/alias lghelp/d' "$rc" 2>/dev/null
        echo " ✓ Cleaned $rc"
    fi
done

# Remove George's config (lives inside install dir)
if [ -d "$LODGE_DIR/.george" ]; then
    printf " Remove George's data ($LODGE_DIR/.george)? [y/N] "
    read -r ans
    if [[ "${ans,,}" == "y"* ]]; then
        rm -rf "$LODGE_DIR/.george"
        echo " ✓ Removed George's config"
    fi
fi

# Remove sandboxes (lives inside install dir)
if [ -d "$LODGE_DIR/.sandboxes" ]; then
    printf " Remove all sandboxes ($LODGE_DIR/.sandboxes)? [y/N] "
    read -r ans
    if [[ "${ans,,}" == "y"* ]]; then
        rm -rf "$LODGE_DIR/.sandboxes"
        echo " ✓ Removed sandboxes"
    fi
fi

# Remove history (lives inside install dir)
rm -f "$LODGE_DIR/.lodge_history"

# Clean any git config entries George may have set
git config --global --unset core.sshCommand 2>/dev/null || true
git config --global --unset user.signingkey 2>/dev/null || true
git config --global --unset commit.gpgsign 2>/dev/null || true
git config --global --unset tag.gpgsign 2>/dev/null || true
git config --global --unset gpg.program 2>/dev/null || true

# Kill any active SSH tunnel left by /remote connect
if [ -f "$LODGE_DIR/.george/remote-tunnel.pid" ]; then
    _tpid=$(cat "$LODGE_DIR/.george/remote-tunnel.pid" 2>/dev/null)
    [ -n "$_tpid" ] && kill "$_tpid" 2>/dev/null
    rm -f "$LODGE_DIR/.george/remote-tunnel.pid"
fi
if [ -f "$LODGE_DIR/.george/remote-watchdog.pid" ]; then
    _wpid=$(cat "$LODGE_DIR/.george/remote-watchdog.pid" 2>/dev/null)
    [ -n "$_wpid" ] && kill "$_wpid" 2>/dev/null
    rm -f "$LODGE_DIR/.george/remote-watchdog.pid"
fi

echo ""
echo " ✓ Blue Lodge uninstalled."
echo " Note: $LODGE_DIR/ source kept. Delete manually if desired:"
echo "   rm -rf $LODGE_DIR"
echo ""
