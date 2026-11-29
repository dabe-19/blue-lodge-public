# Blue Lodge — Native Windows Keep-Awake Helper for WSL2 / k3s Nodes
# Uses Win32 SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) so
# CPU, GPU, WSL2, k3s, and Wi-Fi stay 100% awake even while the screen is
# locked (Win+L) and the display turns off — without preventing screen lock.
#
# Single-instance guarded via named Mutex (Local\BlueLodgeWslKeepAwake).
# Stop cleanly with: scripts/infra/wsl_keep_awake.sh stop

param(
    [int]$PulseSeconds = 60
)

$ErrorActionPreference = "Stop"

$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\BlueLodgeWslKeepAwake", [ref]$createdNew)
if (-not $createdNew) {
    Write-Output "BlueLodge keep-awake is already running."
    exit 0
}

Add-Type -Namespace BlueLodge -Name PowerInterop -MemberDefinition @"
[DllImport("kernel32.dll", CharSet = CharSet.Auto, SetLastError = true)]
public static extern uint SetThreadExecutionState(uint esFlags);
"@

# ES_CONTINUOUS (0x80000000) | ES_SYSTEM_REQUIRED (0x00000001)
# Deliberately omits ES_DISPLAY_REQUIRED so the monitor sleeps and Win+L locks normally.
[uint32]$ES_CONTINUOUS = 2147483648
[uint32]$ES_SYSTEM_REQUIRED = 1
[uint32]$FLAGS = $ES_CONTINUOUS -bor $ES_SYSTEM_REQUIRED

$stateDir = Join-Path $env:LOCALAPPDATA "BlueLodge"
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$pidFile = Join-Path $stateDir "keep_awake.pid"
Set-Content -Path $pidFile -Value $PID -Encoding Ascii

try {
    [void][BlueLodge.PowerInterop]::SetThreadExecutionState($FLAGS)
    while ($true) {
        Start-Sleep -Seconds ([Math]::Max(15, $PulseSeconds))
        # Re-assert periodically so transient power state transitions never clear the flag
        [void][BlueLodge.PowerInterop]::SetThreadExecutionState($FLAGS)
    }
} finally {
    # Release system execution state cleanly on exit
    [void][BlueLodge.PowerInterop]::SetThreadExecutionState($ES_CONTINUOUS)
    Remove-Item -Path $pidFile -Force -ErrorAction SilentlyContinue
    try { $mutex.ReleaseMutex() } catch {}
    $mutex.Dispose()
}
