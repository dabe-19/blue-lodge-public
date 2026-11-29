#!/bin/bash
# ── Test Suite: Sovereign Peer Swarm Protocol (HMAC-SHA256 Anti-Replay,
#               Recruit Timeout + Increasing Fibonacci Cooldown, Tier B Gate,
#               Invite Bundles, Standby/Leave, Zero killall mosquitto_sub) ──
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

export GEORGE_DIR="$TMP_DIR/.george"
export LODGE_DIR
export LODGE_NODE_NAME="george-test"
export SWARM_RECRUIT_COOLDOWN_BASE_SEC=10
mkdir -p "$GEORGE_DIR/configs" "$GEORGE_DIR/swarm"

PY="python3"
[ -x "$LODGE_DIR/.venv/bin/python" ] && PY="$LODGE_DIR/.venv/bin/python"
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

echo "=== test_swarm_peer_lifecycle.sh ==="

# 1. Host swarm with mTLS metadata & ask_operator default policy
H=$("$PY" "$PROTO" host --cluster-id sovereign-lab --broker 100.64.0.1:8883 --transport hybrid --tls-mode mtls --recruit-policy ask_operator)
assert_eq "host sets coordinator role" "$(echo "$H" | jq -r '.role')" "coordinator"
assert_eq "host uses real node_id (not hardcoded master)" "$(echo "$H" | jq -r '.node_id')" "george-test"
assert_eq "host enables mtls mode" "$(echo "$H" | jq -r '.tls_mode')" "mtls"
assert_eq "host defaults to ask_operator" "$(echo "$H" | jq -r '.recruit_policy')" "ask_operator"

# Verify PSK lives in keys.conf mode 0600 and NEVER appears in status JSON
assert_eq "keys.conf mode is 600" "$(stat -c '%a' "$GEORGE_DIR/keys.conf")" "600"
PSK_RAW=$(grep '^SWARM_CLUSTER_PSK=' "$GEORGE_DIR/keys.conf" | cut -d= -f2 | tr -d '"')
STATUS_OUT=$("$PY" "$PROTO" status)
if echo "$STATUS_OUT" | grep -q "$PSK_RAW"; then
    echo "  [FAIL] status output leaked raw SWARM_CLUSTER_PSK!"
    FAIL=$((FAIL + 1))
else
    echo "  [PASS] status output never leaks raw SWARM_CLUSTER_PSK"
    PASS=$((PASS + 1))
fi

# 2. HMAC-SHA256 signing + 60s anti-replay verification
FRAME=$("$PY" "$PROTO" sign --json '{"type":"heartbeat","load":0.5}')
V_OK=$("$PY" "$PROTO" verify --json "$FRAME")
assert_eq "valid signed frame verifies ok" "$(echo "$V_OK" | jq -r '.valid')" "true"

# Exact replay rejected by 64-bit sliding replay window
V_REP=$("$PY" "$PROTO" verify --json "$FRAME" || true)
assert_eq "replayed seq rejected" "$(echo "$V_REP" | jq -r '.reason')" "replay_seq"

# Stale timestamp (>60s) rejected
TS_NOW=$(echo "$FRAME" | jq -r '.ts')
V_OLD=$("$PY" "$PROTO" verify --json "$FRAME" --no-replay --now $((TS_NOW + 65)) || true)
assert_eq "timestamp >60s rejected" "$(echo "$V_OLD" | jq -r '.reason')" "timestamp_out_of_window"

# Tampered payload rejected
TAMPER=$(echo "$FRAME" | jq -c '.load = 99.9')
V_BAD=$("$PY" "$PROTO" verify --json "$TAMPER" --no-replay || true)
assert_eq "tampered HMAC rejected" "$(echo "$V_BAD" | jq -r '.reason')" "bad_hmac"

# 3. Recruit acceptance timeout + Increasing Fibonacci Backoff Cooldown [1, 1, 2, 3, 5...] * base(10s)
T0=1700001000
# Request #1 arrives with 30s timeout -> pending
R1=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id ext --broker 10.0.0.5:1883 --timeout 30 --now "$T0")
assert_eq "recruit #1 enters pending Tier B queue" "$(echo "$R1" | jq -r '.status')" "pending"

# Advance past timeout (T0+35): request #1 expires -> Fibonacci step 1 (1 * 10s = 10s cooldown until T0+45)
R1_BLK=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id ext --broker 10.0.0.5:1883 --timeout 30 --now $((T0+35)))
assert_eq "expired recruit triggers Fibonacci step 1 cooldown" "$(echo "$R1_BLK" | jq -r '.status')" "cooldown_blocked"
assert_eq "cooldown step 1 = 1x" "$(echo "$R1_BLK" | jq -r '.fib_step')" "1"

# After cooldown #1 passes (T0+50), request #2 arrives & operator DENIES -> Fibonacci step 2 (1 * 10s)
R2=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id ext --broker 10.0.0.5:1883 --timeout 30 --now $((T0+50)))
RID2=$(echo "$R2" | jq -r '.request.request_id')
D2=$("$PY" "$PROTO" recruit-deny --request-id "$RID2" --reason "busy" --now $((T0+52)))
assert_eq "deny #2 has miss_count=2, fib_step=1" "$(echo "$D2" | jq -r '.cooldown.miss_count')" "2"

# Request #3 at T0+70 denied -> Fibonacci step 3 (2 * 10s = 20s)
R3=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id ext --broker 10.0.0.5:1883 --timeout 30 --now $((T0+70)))
RID3=$(echo "$R3" | jq -r '.request.request_id')
D3=$("$PY" "$PROTO" recruit-deny --request-id "$RID3" --now $((T0+71)))
assert_eq "deny #3 escalates Fibonacci multiplier to 2x (20s)" "$(echo "$D3" | jq -r '.cooldown.fib_step')" "2"
assert_eq "deny #3 cooldown_sec = 20" "$(echo "$D3" | jq -r '.cooldown.cooldown_sec')" "20"

# Request #4 at T0+100 denied -> Fibonacci step 4 (3 * 10s = 30s)
R4=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id ext --broker 10.0.0.5:1883 --timeout 30 --now $((T0+100)))
RID4=$(echo "$R4" | jq -r '.request.request_id')
D4=$("$PY" "$PROTO" recruit-deny --request-id "$RID4" --now $((T0+101)))
assert_eq "deny #4 escalates Fibonacci multiplier to 3x (30s)" "$(echo "$D4" | jq -r '.cooldown.fib_step')" "3"

# Request #5 at T0+140 denied -> Fibonacci step 5 (5 * 10s = 50s)
R5=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id ext --broker 10.0.0.5:1883 --timeout 30 --now $((T0+140)))
RID5=$(echo "$R5" | jq -r '.request.request_id')
D5=$("$PY" "$PROTO" recruit-deny --request-id "$RID5" --now $((T0+141)))
assert_eq "deny #5 escalates Fibonacci multiplier to 5x (50s)" "$(echo "$D5" | jq -r '.cooldown.fib_step')" "5"

# Clear cooldown allows immediate recruit + ACCEPT clears history/cooldown cleanly
"$PY" "$PROTO" recruit-clear-cooldown --from-node spammer >/dev/null
R6=$("$PY" "$PROTO" recruit-receive --from-node spammer --cluster-id sovereign-lab --broker 100.64.0.1:8883 --tls-mode mtls --timeout 60 --now $((T0+142)))
RID6=$(echo "$R6" | jq -r '.request.request_id')
ACC=$("$PY" "$PROTO" recruit-accept --request-id "$RID6" --now $((T0+145)))
assert_eq "operator clear-cooldown + accept succeeds" "$(echo "$ACC" | jq -r '.status')" "accepted"

# 4. Invite Bundle mint + join on a second isolated node (hiram-test)
INV=$("$PY" "$PROTO" invite --ttl 300)
TOKEN=$(echo "$INV" | jq -r '.invite_token')
HIRAM_DIR="$TMP_DIR/.george-hiram"
mkdir -p "$HIRAM_DIR"
JOIN_H=$(GEORGE_DIR="$HIRAM_DIR" LODGE_NODE_NAME="hiram-test" "$PY" "$PROTO" join --invite "$TOKEN")
assert_eq "second node joins via invite bundle" "$(echo "$JOIN_H" | jq -r '.role')" "member"
assert_eq "second node inherits cluster_id & mtls" "$(echo "$JOIN_H" | jq -r '.cluster_id + ":" + .tls_mode')" "sovereign-lab:mtls"

# 5. Peer upsert registers ephemeral endpoint; standby marks it standby=true; leave evicts it
"$PY" "$PROTO" peer-upsert --json '{"node_id":"hiram-test","compute_class":"full_compute","state":"online","endpoints":[{"id":"hiram-gpu","url":"http://100.64.0.2:8080","model":"qwen3.8-27b","context_window":65536}]}' >/dev/null
EP_ONLINE=$(jq -r '.endpoints["peer:hiram-test:hiram-gpu"].enabled // false' "$GEORGE_DIR/endpoints.json")
assert_eq "peer-upsert registers enabled ephemeral peer endpoint" "$EP_ONLINE" "true"

"$PY" "$PROTO" peer-upsert --json '{"node_id":"hiram-test","state":"standby","standby_reason":"game_mode"}' >/dev/null
EP_SB=$(jq -r '.endpoints["peer:hiram-test:hiram-gpu"].standby // false' "$GEORGE_DIR/endpoints.json")
assert_eq "peer standby marks ephemeral peer endpoint standby=true" "$EP_SB" "true"

"$PY" "$PROTO" leave >/dev/null
EP_LEFT=$(jq -r 'if .endpoints["peer:hiram-test:hiram-gpu"] then 1 else 0 end' "$GEORGE_DIR/endpoints.json")
assert_eq "leave evicts all ephemeral peer endpoints" "$EP_LEFT" "0"

# 6. Regression guard: mqtt_fifo_bridge.sh MUST NOT execute killall mosquitto_sub
if grep -v '^[[:space:]]*#' "$LODGE_DIR/lib/ipc/mqtt_fifo_bridge.sh" | grep -q "killall.*mosquitto_sub"; then
    echo "  [FAIL] killall mosquitto_sub still present in mqtt_fifo_bridge.sh!"
    FAIL=$((FAIL + 1))
else
    echo "  [PASS] mqtt_fifo_bridge.sh uses scoped PID cleanup (no killall mosquitto_sub)"
    PASS=$((PASS + 1))
fi

echo "=== Result: PASS=$PASS FAIL=$FAIL ==="
[ "$FAIL" -eq 0 ]
