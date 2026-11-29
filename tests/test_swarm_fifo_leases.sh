#!/bin/bash
# ── Test Suite: Bounded-Peer Priority FIFO IPC State Machine (Local, MQTT Arbiter & HTTP) ──
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

export GEORGE_DIR="$TMP_DIR/.george"
export LODGE_DIR
export IPC_MAX_TRACKED_PEERS=4
mkdir -p "$GEORGE_DIR/swarm" "$GEORGE_DIR/ipc"

PY="python3"
[ -x "$LODGE_DIR/.venv/bin/python" ] && PY="$LODGE_DIR/.venv/bin/python"
LM="$LODGE_DIR/lib/ipc/lease_manager.py"
ARB="$LODGE_DIR/lib/ipc/swarm_lease_arbiter.py"
PROTO="$LODGE_DIR/lib/agents/swarm_protocol.py"

PASS=0
FAIL=0
assert_eq() {
    local desc="$1" got="$2" exp="$3"
    if [ "$got" = "$exp" ]; then
        echo "  [PASS] $desc"
        PASS=$((PASS + 1))
    else
        echo "  [FAIL] $desc (got='$got' expected='$exp')"
        FAIL=$((FAIL + 1))
    fi
}

echo "=== test_swarm_fifo_leases.sh ==="

NOW=1700000000

# 1. Exclusive 1-slot acquire + priority FIFO ordering + spillover
R1=$("$PY" "$LM" acquire --endpoint gpu-a --node george --task t-cron --priority 50 --ttl 60 --now "$NOW")
assert_eq "initial acquire granted" "$(echo "$R1" | jq -r '.granted')" "true"
L1=$(echo "$R1" | jq -r '.lease.lease_id')

# Spillover request while busy returns BUSY_SPILLOVER immediately (no queue)
R_SPILL=$("$PY" "$LM" acquire --endpoint gpu-a --node phone --task t-eval --priority 40 --allow-spillover --compute-class hybrid_edge --transport http --now $((NOW+1)) || true)
assert_eq "allow_spillover returns BUSY_SPILLOVER when busy" "$(echo "$R_SPILL" | jq -r '.decision')" "BUSY_SPILLOVER"

# Two queued waiters: prio=40 then prio=85 -> prio=85 MUST jump ahead in priority FIFO order!
"$PY" "$LM" acquire --endpoint gpu-a --node worker-1 --task t-low --priority 40 --now $((NOW+2)) >/dev/null || true
"$PY" "$LM" acquire --endpoint gpu-a --node hiram --task t-high --priority 85 --transport mqtt --now $((NOW+3)) >/dev/null || true

# Release L1 -> hiram (prio 85) MUST be promoted ahead of worker-1 (prio 40)
REL=$("$PY" "$LM" release --endpoint gpu-a --lease-id "$L1" --now $((NOW+4)))
assert_eq "release promotes highest-priority waiter (hiram prio 85)" "$(echo "$REL" | jq -r '.promoted[0].node_id')" "hiram"

# 2. Local human preemption (prio=100) preempts prio=85 & records BACKPRESSURE on preempted peer
R_HUM=$("$PY" "$LM" acquire --endpoint gpu-a --node george --task t-human --priority 100 --now $((NOW+5)))
assert_eq "human prio=100 preempts background lease" "$(echo "$R_HUM" | jq -r '.granted')" "true"
ST=$("$PY" "$LM" status --endpoint gpu-a --now $((NOW+5)))
assert_eq "preempted peer hiram marked BACKPRESSURE" "$(echo "$ST" | jq -r '.peers.hiram.state')" "BACKPRESSURE"
assert_eq "endpoint status reflects BACKPRESSURE with waiter queued" "$(echo "$ST" | jq -r '.status')" "BACKPRESSURE"

# 3. Bounded Peer Table (IPC_MAX_TRACKED_PEERS=4): adding 6 distinct peers MUST cap at 4 via LRU eviction!
for i in 1 2 3 4 5 6; do
    "$PY" "$LM" acquire --endpoint gpu-bound --node "peer-$i" --task "tk-$i" --priority 50 --allow-spillover --now $((NOW + 10 + i)) >/dev/null || true
done
B_CNT=$("$PY" "$LM" status --endpoint gpu-bound --now $((NOW+20)) | jq -r '.peers | length')
B_EVICT=$("$PY" "$LM" status --endpoint gpu-bound --now $((NOW+20)) | jq -r '.stats.evicted_peers')
assert_eq "bounded peer table caps at IPC_MAX_TRACKED_PEERS=4" "$B_CNT" "4"
if [ "$B_EVICT" -ge 2 ]; then
    echo "  [PASS] LRU eviction counter incremented ($B_EVICT evicted)"
    PASS=$((PASS + 1))
else
    echo "  [FAIL] expected >=2 evicted peers, got $B_EVICT"
    FAIL=$((FAIL + 1))
fi

# 4. TTL auto-reaping on crashed/abandoned lease
"$PY" "$LM" acquire --endpoint gpu-ttl --node ghost --task t-ghost --priority 60 --ttl 30 --now "$NOW" >/dev/null
R_AFTER_TTL=$("$PY" "$LM" acquire --endpoint gpu-ttl --node george --task t-live --priority 50 --now $((NOW+35)))
assert_eq "expired lease auto-reaped after TTL" "$(echo "$R_AFTER_TTL" | jq -r '.granted')" "true"

# 5. Game Mode STANDBY & RESUME
"$PY" "$LM" standby --endpoint gpu-ttl --reason game_mode --now $((NOW+36)) >/dev/null
R_SB=$("$PY" "$LM" acquire --endpoint gpu-ttl --node hiram --task t-blocked --priority 95 --now $((NOW+37)) || true)
assert_eq "STANDBY rejects new lease acquisitions" "$(echo "$R_SB" | jq -r '.decision')" "STANDBY"
"$PY" "$LM" resume --endpoint gpu-ttl --now $((NOW+38)) >/dev/null
"$PY" "$LM" unstick --endpoint gpu-ttl --now $((NOW+38)) >/dev/null
R_RES=$("$PY" "$LM" acquire --endpoint gpu-ttl --node hiram --task t-ok --priority 80 --now $((NOW+39)))
assert_eq "resume allows acquisitions again" "$(echo "$R_RES" | jq -r '.granted')" "true"

# 6. multi_slot with reserve_human_slot=true (2 slots: 1 background + 1 reserved for prio>=90)
R_M1=$("$PY" "$LM" acquire --endpoint gpu-multi --node n1 --task bg1 --priority 50 --mode multi_slot --max-slots 2 --reserve-human-slot --now "$NOW")
R_M2=$("$PY" "$LM" acquire --endpoint gpu-multi --node n2 --task bg2 --priority 50 --allow-spillover --now $((NOW+1)) || true)
R_M3=$("$PY" "$LM" acquire --endpoint gpu-multi --node n3 --task hum1 --priority 100 --now $((NOW+2)))
assert_eq "multi_slot grants first background slot" "$(echo "$R_M1" | jq -r '.granted')" "true"
assert_eq "multi_slot reserves 2nd slot from background peer" "$(echo "$R_M2" | jq -r '.decision')" "BUSY_SPILLOVER"
assert_eq "multi_slot grants reserved human slot to prio=100" "$(echo "$R_M3" | jq -r '.granted')" "true"

# 7. MQTT Arbiter handle-frame: rejects unsigned/forged frame (fail-closed), accepts valid HMAC-SHA256 frame
"$PY" "$PROTO" host --cluster-id test-swarm --broker 127.0.0.1:1883 >/dev/null
BAD_ARB=$("$PY" "$ARB" handle-frame --topic "lodge/swarm/test-swarm/leases/gpu-mqtt/req" --cluster-id test-swarm --endpoint gpu-mqtt --json '{"sender":"evil","task_id":"x","priority":100}' || true)
assert_eq "MQTT arbiter rejects unsigned frame (fail-closed)" "$(echo "$BAD_ARB" | jq -r '.rejected')" "true"

SIGNED=$("$PY" "$PROTO" sign --json '{"sender":"hiram","task_id":"mqtt-t1","priority":85,"compute_class":"full_compute"}')
GOOD_ARB=$("$PY" "$ARB" handle-frame --topic "lodge/swarm/test-swarm/leases/gpu-mqtt/req" --cluster-id test-swarm --endpoint gpu-mqtt --json "$SIGNED")
assert_eq "MQTT arbiter grants signed HMAC-SHA256 lease request" "$(echo "$GOOD_ARB" | jq -r '.reply.granted')" "true"

# Replay of exact same signed frame MUST be rejected by 64-bit sliding replay window!
REPLAY_ARB=$("$PY" "$ARB" handle-frame --topic "lodge/swarm/test-swarm/leases/gpu-mqtt/req" --cluster-id test-swarm --endpoint gpu-mqtt --json "$SIGNED" || true)
assert_eq "MQTT arbiter rejects replayed signed frame" "$(echo "$REPLAY_ARB" | jq -r '.reason')" "replay_seq"

echo "=== Result: PASS=$PASS FAIL=$FAIL ==="
[ "$FAIL" -eq 0 ]
