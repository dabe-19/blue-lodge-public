#!/usr/bin/env bash
# Blue Lodge — Native WSL2 + Windows Keep-Awake Manager
# Keeps WSL2/k3s/Hiram/George working while the Windows laptop is locked (Win+L)
# and display is off, using only native Windows APIs (SetThreadExecutionState)
# and .wslconfig (vmIdleTimeout=-1). Zero third-party tools, zero admin required.
#
# Usage:
#   bash scripts/infra/wsl_keep_awake.sh status
#   bash scripts/infra/wsl_keep_awake.sh ensure-wslconfig
#   bash scripts/infra/wsl_keep_awake.sh start
#   bash scripts/infra/wsl_keep_awake.sh stop
#   bash scripts/infra/wsl_keep_awake.sh install-task     # Auto-start at Windows logon + start now
#   bash scripts/infra/wsl_keep_awake.sh uninstall-task   # Stop + remove Windows logon task
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PS1_SRC="$LODGE_DIR/scripts/infra/wsl_keep_awake.ps1"
TASK_NAME="BlueLodge-KeepAwake"

if ! grep -qi microsoft /proc/version 2>/dev/null; then
    echo "[keep-awake] Not running under WSL2; nothing to configure on Windows."
    exit 0
fi

_win_env() {
    timeout 5 /mnt/c/Windows/System32/cmd.exe /c "echo %$1%" </dev/null 2>/dev/null | tr -d '\r' | tail -n 1
}

_win_to_wsl() {
    local p="$1"
    if command -v wslpath >/dev/null 2>&1; then
        wslpath -u "$p"
    else
        local drv="${p:0:1}"
        printf '/mnt/%s%s\n' "${drv,,}" "${p:2}" | tr '\\' '/'
    fi
}

WIN_PROFILE="$(_win_env USERPROFILE)"
WIN_LOCALAPPDATA="$(_win_env LOCALAPPDATA)"
[ -n "$WIN_PROFILE" ] || { echo "[keep-awake] ERROR: Could not resolve Windows %USERPROFILE%" >&2; exit 1; }
[ -n "$WIN_LOCALAPPDATA" ] || WIN_LOCALAPPDATA="${WIN_PROFILE}\\AppData\\Local"

WSL_PROFILE="$(_win_to_wsl "$WIN_PROFILE")"
WSL_LOCALAPPDATA="$(_win_to_wsl "$WIN_LOCALAPPDATA")"
WSL_CONFIG_FILE="${WSL_PROFILE}/.wslconfig"
WIN_DEST_DIR="${WIN_LOCALAPPDATA}\\BlueLodge"
WSL_DEST_DIR="${WSL_LOCALAPPDATA}/BlueLodge"
WIN_PS1_DEST="${WIN_DEST_DIR}\\wsl_keep_awake.ps1"
WSL_PS1_DEST="${WSL_DEST_DIR}/wsl_keep_awake.ps1"
WSL_PID_FILE="${WSL_DEST_DIR}/keep_awake.pid"

_sync_ps1() {
    mkdir -p "$WSL_DEST_DIR"
    cp -f "$PS1_SRC" "$WSL_PS1_DEST"
}

_get_running_pid() {
    [ -f "$WSL_PID_FILE" ] || return 1
    local pid
    pid="$(tr -dc '0-9' < "$WSL_PID_FILE" 2>/dev/null || true)"
    [ -n "$pid" ] || return 1
    if timeout 5 /mnt/c/Windows/System32/tasklist.exe /FI "PID eq ${pid}" /NH </dev/null 2>/dev/null | grep -qi "powershell"; then
        echo "$pid"
        return 0
    fi
    return 1
}

cmd_ensure_wslconfig() {
    if [ ! -f "$WSL_CONFIG_FILE" ]; then
        printf '[wsl2]\nvmIdleTimeout=-1\n' > "$WSL_CONFIG_FILE"
        echo "[✓] Created ${WSL_CONFIG_FILE} with vmIdleTimeout=-1 (prevents WSL2 idle shutdown)."
        return 0
    fi
    if grep -qiE '^[[:space:]]*vmIdleTimeout[[:space:]]*=' "$WSL_CONFIG_FILE"; then
        sed -i -E 's/^[[:space:]]*vmIdleTimeout[[:space:]]*=.*/vmIdleTimeout=-1/I' "$WSL_CONFIG_FILE"
        echo "[✓] Updated vmIdleTimeout=-1 in ${WSL_CONFIG_FILE}."
    elif grep -qiE '^[[:space:]]*\[wsl2\][[:space:]]*$' "$WSL_CONFIG_FILE"; then
        python3 - "$WSL_CONFIG_FILE" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
out = []
inserted = False
for ln in lines:
    out.append(ln)
    if not inserted and ln.strip().lower() == "[wsl2]":
        out.append("vmIdleTimeout=-1")
        inserted = True
p.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
        echo "[✓] Added vmIdleTimeout=-1 under [wsl2] in ${WSL_CONFIG_FILE}."
    else
        printf '\n[wsl2]\nvmIdleTimeout=-1\n' >> "$WSL_CONFIG_FILE"
        echo "[✓] Appended [wsl2] vmIdleTimeout=-1 to ${WSL_CONFIG_FILE}."
    fi
    echo "    Note: .wslconfig changes take full effect on the next 'wsl --shutdown' / reboot."
}

cmd_start() {
    _sync_ps1
    local existing=""
    if existing="$(_get_running_pid 2>/dev/null)"; then
        echo "[✓] Windows keep-awake already active (Windows PID ${existing})."
        return 0
    fi
    # Use a tiny VBScript launcher via wscript.exe so Windows detaches completely with zero pipe inheritance
    local vbs_wsl="${WSL_DEST_DIR}/launch_keep_awake.vbs"
    local vbs_win="${WIN_DEST_DIR}\\launch_keep_awake.vbs"
    cat > "$vbs_wsl" <<EOF
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ""${WIN_PS1_DEST}""", 0, False
EOF
    timeout 8 /mnt/c/Windows/System32/wscript.exe //B //Nologo "$vbs_win" </dev/null >/dev/null 2>&1 || true
    sleep 2
    if existing="$(_get_running_pid 2>/dev/null)"; then
        echo "[✓] Started native Windows keep-awake (Windows PID ${existing}, ES_SYSTEM_REQUIRED)."
    else
        echo "[!] Launched keep-awake helper; run '$0 status' in a moment to verify PID."
    fi
}

cmd_stop() {
    local pid=""
    if pid="$(_get_running_pid 2>/dev/null)"; then
        timeout 5 /mnt/c/Windows/System32/taskkill.exe /PID "$pid" /T /F </dev/null >/dev/null 2>&1 || true
        rm -f "$WSL_PID_FILE" 2>/dev/null || true
        echo "[✓] Stopped Windows keep-awake (PID ${pid})."
    else
        rm -f "$WSL_PID_FILE" 2>/dev/null || true
        echo "[✓] Windows keep-awake was not running."
    fi
}

cmd_install_task() {
    cmd_ensure_wslconfig
    _sync_ps1
    local tr_cmd="powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File \"${WIN_PS1_DEST}\""
    if timeout 8 /mnt/c/Windows/System32/schtasks.exe /Create /F \
        /SC ONLOGON \
        /TN "$TASK_NAME" \
        /TR "$tr_cmd" </dev/null >/dev/null 2>&1; then
        echo "[✓] Installed Windows logon Scheduled Task '${TASK_NAME}' (no admin required)."
    else
        echo "[!] schtasks /Create failed (policy restriction?); falling back to per-user Startup folder."
        local startup_dir="${WSL_PROFILE}/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"
        mkdir -p "$startup_dir"
        cat > "${startup_dir}/BlueLodge-KeepAwake.vbs" <<EOF
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ""${WIN_PS1_DEST}""", 0, False
EOF
        echo "[✓] Installed Startup launcher: ${startup_dir}/BlueLodge-KeepAwake.vbs"
    fi
    cmd_start
}

cmd_uninstall_task() {
    cmd_stop
    timeout 5 /mnt/c/Windows/System32/schtasks.exe /Delete /F /TN "$TASK_NAME" </dev/null >/dev/null 2>&1 || true
    rm -f "${WSL_PROFILE}/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/BlueLodge-KeepAwake.vbs" 2>/dev/null || true
    rm -rf "$WSL_DEST_DIR" 2>/dev/null || true
    echo "[✓] Removed Windows keep-awake task and helper files."
}

cmd_status() {
    echo "=== Blue Lodge WSL2 / Windows Keep-Awake Status ==="
    if [ -f "$WSL_CONFIG_FILE" ] && grep -qiE '^[[:space:]]*vmIdleTimeout[[:space:]]*=[[:space:]]*-1' "$WSL_CONFIG_FILE"; then
        echo "[✓] .wslconfig: vmIdleTimeout=-1 (${WSL_CONFIG_FILE})"
    else
        echo "[ ] .wslconfig: vmIdleTimeout=-1 NOT set (${WSL_CONFIG_FILE})"
    fi
    local pid=""
    if pid="$(_get_running_pid 2>/dev/null)"; then
        echo "[✓] Keep-awake process: RUNNING (Windows PID ${pid} · ES_CONTINUOUS|ES_SYSTEM_REQUIRED)"
    else
        echo "[ ] Keep-awake process: STOPPED"
    fi
    if timeout 5 /mnt/c/Windows/System32/schtasks.exe /Query /TN "$TASK_NAME" </dev/null >/dev/null 2>&1; then
        echo "[✓] Windows Logon Task: INSTALLED (${TASK_NAME})"
    elif [ -f "${WSL_PROFILE}/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/BlueLodge-KeepAwake.vbs" ]; then
        echo "[✓] Windows Startup VBS: INSTALLED (BlueLodge-KeepAwake.vbs)"
    else
        echo "[ ] Windows Auto-Start: NOT installed"
    fi
}

case "${1:-status}" in
    status) cmd_status ;;
    ensure-wslconfig) cmd_ensure_wslconfig ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    install-task|install) cmd_install_task ;;
    uninstall-task|uninstall) cmd_uninstall_task ;;
    *)
        echo "Usage: $0 [status|ensure-wslconfig|start|stop|install-task|uninstall-task]"
        exit 1
        ;;
esac
