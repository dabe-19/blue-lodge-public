#!/bin/bash
# Blue Lodge Sovereign Swarm — Stateless Cron / Batch Offload Wrapper (Phase 4)
#
# Attempts to offload a stateless research/review/backtest task to an online, idle,
# capability-matched swarm peer over mTLS MQTT (`delivery_mode=backchannel`).
#
# Exit codes:
#   0 — Peer completed the task cleanly; verified deliverable written to --output
#       (and posted locally to --reply-channel by this originating node if set).
#   2 — Transparent local fallback requested (offload disabled, no idle capable peer,
#       peer yielded/preempted, daily quota reached, or peer failed). Caller should
#       immediately run its normal local pipeline.
#   1 — Usage / argument error.

set -euo pipefail

LODGE_DIR="${LODGE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
WORKLOAD_CLASS="web_research"
REQUIRE_CAPS="web_search"
OUTPUT_FILE=""
REPLY_CHANNEL=""
EXEC_CLASS=""
TIMEOUT_SEC=0
PEER="auto"
IS_CRON=0
PROMPT=""
PROMPT_FILE=""

while [ $# -gt 0 ]; do
    case "$1" in
        --class|--workload-class) WORKLOAD_CLASS="${2:-web_research}"; shift 2 ;;
        --caps|--require-caps) REQUIRE_CAPS="${2:-}"; shift 2 ;;
        --output) OUTPUT_FILE="${2:-}"; shift 2 ;;
        --reply-channel) REPLY_CHANNEL="${2:-}"; shift 2 ;;
        --execution-class) EXEC_CLASS="${2:-}"; shift 2 ;;
        --timeout-sec) TIMEOUT_SEC="${2:-0}"; shift 2 ;;
        --peer) PEER="${2:-auto}"; shift 2 ;;
        --cron) IS_CRON=1; shift ;;
        --prompt) PROMPT="${2:-}"; shift 2 ;;
        --prompt-file) PROMPT_FILE="${2:-}"; shift 2 ;;
        *) echo "Unknown arg: $1" >&2; exit 1 ;;
    esac
done

if [ -z "$PROMPT" ] && [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ]; then
    PROMPT=$(cat "$PROMPT_FILE")
fi
if [ -z "$PROMPT" ]; then
    echo "offload_or_local.sh: --prompt or --prompt-file is required" >&2
    exit 1
fi

PY_BIN="python3"
[ -x "$LODGE_DIR/.venv/bin/python" ] && PY_BIN="$LODGE_DIR/.venv/bin/python"

cmd=("$PY_BIN" "$LODGE_DIR/lib/agents/swarm_daemon.py" "offload-run"
    "--workload-class" "$WORKLOAD_CLASS"
    "--peer" "$PEER"
    "--objective" "$PROMPT"
)
[ -n "$REQUIRE_CAPS" ] && cmd+=("--require-cap" "$REQUIRE_CAPS")
[ -n "$OUTPUT_FILE" ] && cmd+=("--output" "$OUTPUT_FILE")
[ -n "$REPLY_CHANNEL" ] && cmd+=("--reply-channel" "$REPLY_CHANNEL")
[ -n "$EXEC_CLASS" ] && cmd+=("--execution-class" "$EXEC_CLASS")
[ "${TIMEOUT_SEC:-0}" -gt 0 ] 2>/dev/null && cmd+=("--timeout-sec" "$TIMEOUT_SEC")
[ "$IS_CRON" -eq 1 ] && cmd+=("--cron")

set +e
out=$("${cmd[@]}" 2>&1)
rc=$?
set -e

if [ "$rc" -eq 0 ]; then
    peer_used=$(printf '%s' "$out" | jq -r '.executed_by // "peer"' 2>/dev/null || echo "peer")
    tid=$(printf '%s' "$out" | jq -r '.task_id // "-"' 2>/dev/null || echo "-")
    echo "[swarm-offload] Completed by idle peer '${peer_used}' (task=${tid}, class=${WORKLOAD_CLASS})"
    exit 0
fi

reason=$(printf '%s' "$out" | jq -r '.reason // .error // "fallback"' 2>/dev/null || echo "fallback")
echo "[swarm-offload] Falling back to local execution (reason=${reason})"
exit 2
