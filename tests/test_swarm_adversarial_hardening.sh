#!/bin/bash
# ── Adversarial Hardening & Live MQTT Agent-Mesh Verification Suite (v2.2) ──
# Tests:
#  1. Concurrent flock RMW stress on endpoints_store.py & keys.conf (0 lost updates)
#  2. Topic+cluster HMAC binding (rejects cross-topic & cross-cluster replay)
#  3. 64-bit sliding replay bitmap (defeats 600-msg ring-eviction replay + handles out-of-order)
#  4. Role-based authZ on arbiter `ctrl` (thin_client rejected, owner/coordinator accepted)
#  5. Tiered class quotas + EWMA RTT latency eviction + 20% hysteresis + pinned peer immunity
#  6. Clock-skew immunity: +3600s skewed peer still gets exact monotonic RTT & Cristian offset
#  7. HTTP provisional OFFERED 10s claim window (no 120s phantom slot deadlocks)
#  8. Strict equal-priority FIFO (no line-jumping) + bounded priority aging (capped at 89)
#  9. Anti-Sybil global recruit bucket & pending queue cap
# 10. Stdin JSON join (zero PSK/invite in argv)
# 11. Live Mosquitto George <-> Hiram signed PING/PONG (real RTT) + Antigravity agent chat!
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
DAEMON_PIDS=()
cleanup() {
    for p in "${DAEMON_PIDS[@]:-}"; do
        [ -n "$p" ] && kill -TERM "$p" 2>/dev/null || true
    done
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT

PY="python3"
[ -x "$LODGE_DIR/.venv/bin/python" ] && PY="$LODGE_DIR/.venv/bin/python"

STORE="$LODGE_DIR/lib/core/endpoints_store.py"
PROTO="$LODGE_DIR/lib/agents/swarm_protocol.py"
DAEMON="$LODGE_DIR/lib/agents/swarm_daemon.py"
LM="$LODGE_DIR/lib/ipc/lease_manager.py"
ARB="$LODGE_DIR/lib/ipc/swarm_lease_arbiter.py"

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

echo "=== test_swarm_adversarial_hardening.sh ==="

# ── 1. Concurrent flock RMW stress on endpoints.json & keys.conf ────────────
export GEORGE_DIR="$TMP_DIR/g1"
mkdir -p "$GEORGE_DIR/configs"
PIDS=()
for i in $(seq 1 8); do
    (
        GEORGE_DIR="$GEORGE_DIR" "$PY" "$STORE" upsert --json "{\"id\":\"ep-$i\",\"url\":\"http://10.0.0.$i:8080\",\"kind\":\"standalone_shared\"}" >/dev/null
        printf 'val-%s\n' "$i" | GEORGE_DIR="$GEORGE_DIR" "$PY" "$STORE" save-secret "CONC_KEY_$i" >/dev/null
    ) &
    PIDS+=($!)
done
for pid in "${PIDS[@]}"; do wait "$pid"; done

EP_CNT=$(GEORGE_DIR="$GEORGE_DIR" "$PY" "$STORE" show | jq -r '[.endpoints | keys[] | select(startswith("ep-"))] | length')
KEY_CNT=$(GEORGE_DIR="$GEORGE_DIR" "$PY" "$STORE" secret-refs | jq -r '[.secret_refs[] | select(startswith("CONC_KEY_"))] | length')
assert_eq "concurrent 8x endpoints upsert lost 0 updates" "$EP_CNT" "8"
assert_eq "concurrent 8x keys.conf saves lost 0 updates" "$KEY_CNT" "8"

# ── 2 & 3. Cross-topic/cluster replay + 64-bit sliding replay + out-of-order ─
export GEORGE_DIR="$TMP_DIR/g2"
export LODGE_NODE_NAME="george-sec"
mkdir -p "$GEORGE_DIR"
"$PY" "$PROTO" host --cluster-id cluster-alpha --broker 127.0.0.1:1883 >/dev/null

F_BOUND=$("$PY" "$PROTO" sign --topic "lodge/swarm/cluster-alpha/leases/ep1/ctrl" --cluster-id "cluster-alpha" --json '{"action":"drain"}')
# Cross-topic replay rejected
CT_RES=$("$PY" "$PROTO" verify --expected-topic "lodge/swarm/cluster-alpha/leases/ep2/ctrl" --expected-cluster-id "cluster-alpha" --json "$F_BOUND" || true)
assert_eq "cross-topic replay rejected (topic_mismatch)" "$(echo "$CT_RES" | jq -r '.reason')" "topic_mismatch"
# Cross-cluster replay rejected
CC_RES=$("$PY" "$PROTO" verify --expected-topic "lodge/swarm/cluster-alpha/leases/ep1/ctrl" --expected-cluster-id "cluster-beta" --json "$F_BOUND" || true)
assert_eq "cross-cluster replay rejected (cluster_mismatch)" "$(echo "$CC_RES" | jq -r '.reason')" "cluster_mismatch"
# Exact topic+cluster accepted
OK_RES=$("$PY" "$PROTO" verify --expected-topic "lodge/swarm/cluster-alpha/leases/ep1/ctrl" --expected-cluster-id "cluster-alpha" --json "$F_BOUND")
assert_eq "exact topic+cluster verified ok" "$(echo "$OK_RES" | jq -r '.valid')" "true"

# 64-bit sliding bitmap: out-of-order + 70-frame burst defeats old-frame replay!
"$PY" - "$LODGE_DIR" "$GEORGE_DIR" << 'PYEOF'
import os, sys, time
sys.path.insert(0, os.path.join(sys.argv[1], "lib", "agents"))
os.environ["GEORGE_DIR"] = sys.argv[2]
import swarm_protocol as sp

# Generate 70 valid frames from sender "burst-node"
frames = [sp.sign_frame({"n": i}, sender="burst-node", topic="t/1", cluster_id="cluster-alpha") for i in range(70)]
# Deliver seq 10, then 12, then 11 (out of order -> all MUST pass!)
for idx in (9, 11, 10):
    ok, r = sp.verify_frame(frames[idx], expected_topic="t/1", expected_cluster_id="cluster-alpha")
    assert ok, f"out-of-order frame {idx} failed: {r}"
# Replay frame 11 -> MUST fail with replay_seq!
ok, r = sp.verify_frame(frames[10], expected_topic="t/1", expected_cluster_id="cluster-alpha")
assert not ok and r == "replay_seq", f"expected replay_seq, got {ok}/{r}"
# Deliver frame 69 (advances max_seq past 64 window) -> then frame 0 MUST fail with seq_too_old!
ok, r = sp.verify_frame(frames[69], expected_topic="t/1", expected_cluster_id="cluster-alpha")
assert ok, f"frame 69 failed: {r}"
ok, r = sp.verify_frame(frames[0], expected_topic="t/1", expected_cluster_id="cluster-alpha")
assert not ok and r == "seq_too_old", f"expected seq_too_old, got {ok}/{r}"
print("SLIDING_WINDOW_OK")
PYEOF
assert_eq "64-bit sliding replay window (out-of-order + replay + seq_too_old)" "$?" "0"

# ── 4. Role-based authZ on arbiter `ctrl` ───────────────────────────────────
F_THIN=$("$PY" "$PROTO" sign --topic "lodge/swarm/cluster-alpha/leases/gpu1/ctrl" --cluster-id "cluster-alpha" --json '{"sender":"thin-pi","action":"drain"}')
THIN_RES=$("$PY" "$ARB" handle-frame --topic "lodge/swarm/cluster-alpha/leases/gpu1/ctrl" --cluster-id "cluster-alpha" --endpoint "gpu1" --owner-node "george-sec" --json "$F_THIN" || true)
assert_eq "unauthorized thin_client ctrl:drain rejected" "$(echo "$THIN_RES" | jq -r '.reason')" "unauthorized_ctrl"

F_OWN=$("$PY" "$PROTO" sign --topic "lodge/swarm/cluster-alpha/leases/gpu1/ctrl" --cluster-id "cluster-alpha" --json '{"sender":"george-sec","action":"drain"}')
OWN_RES=$("$PY" "$ARB" handle-frame --topic "lodge/swarm/cluster-alpha/leases/gpu1/ctrl" --cluster-id "cluster-alpha" --endpoint "gpu1" --owner-node "george-sec" --json "$F_OWN")
assert_eq "owner ctrl:drain accepted" "$(echo "$OWN_RES" | jq -r '.reply.status')" "DRAINING"

# ── 5. Tiered class quotas + EWMA RTT latency eviction + hysteresis + pinned ─
export SWARM_TIER_QUOTAS='{"full_compute":2,"standalone_endpoint":2,"hybrid_edge":2,"thin_client":2}'
T0=1700010000
# Pin hiram in full_compute (200ms) + add slow peer (300ms)
"$PY" "$PROTO" peer-upsert --now "$T0" --json '{"node_id":"hiram","compute_class":"full_compute","pinned":true,"ewma_rtt_ms":200}' >/dev/null
"$PY" "$PROTO" peer-upsert --now "$T0" --json '{"node_id":"slow-gpu","compute_class":"full_compute","ewma_rtt_ms":300}' >/dev/null
# Fill thin_client bucket (2 peers: 50ms and 100ms) -> MUST NOT touch full_compute!
"$PY" "$PROTO" peer-upsert --now "$T0" --json '{"node_id":"pi-fast","compute_class":"thin_client","ewma_rtt_ms":50}' >/dev/null
"$PY" "$PROTO" peer-upsert --now "$T0" --json '{"node_id":"pi-slow","compute_class":"thin_client","ewma_rtt_ms":100}' >/dev/null
# Hysteresis test (after 60s dwell): 90ms candidate vs 100ms worst (<20% & <15ms) -> REJECTED!
HYST=$("$PY" "$PROTO" peer-upsert --now $((T0+70)) --json '{"node_id":"pi-marginal","compute_class":"thin_client","ewma_rtt_ms":90}')
assert_eq "hysteresis blocks marginal 90ms peer from thrashing 100ms peer" "$(echo "$HYST" | jq -r '.reason')" "rejected_latency_hysteresis"
# Fast 15ms candidate beats 100ms worst by 85ms (>20%) -> EVICTS pi-slow, preserves hiram!
FAST=$("$PY" "$PROTO" peer-upsert --now $((T0+75)) --json '{"node_id":"pi-turbo","compute_class":"thin_client","ewma_rtt_ms":15}')
assert_eq "fast 15ms thin_client evicts worst-latency pi-slow" "$(echo "$FAST" | jq -r '.evicted_peer')" "pi-slow"
HAS_HIRAM=$("$PY" "$PROTO" status | jq -r '[.peers[] | select(.node_id == "hiram")] | length')
assert_eq "pinned full_compute peer hiram untouched by thin_client churn" "$HAS_HIRAM" "1"

# ── 6. Clock-skew immunity (+3600s skewed peer -> exact RTT & Cristian offset)
"$PY" - "$LODGE_DIR" "$GEORGE_DIR" << 'PYEOF'
import os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "lib", "agents"))
os.environ["GEORGE_DIR"] = sys.argv[2]
import swarm_protocol as sp

# Simulate local wall clock 3600s behind coordinator, local monotonic clock advances 24ms, remote proc=4ms
pong = {
    "from_node": "hiram",
    "t_req_mono_ms": 100000,
    "proc_ms": 4.0,
    "coord_wall_ms": 1700003600000,  # +3600s ahead of local wall
}
m = sp.record_pong(pong, now_mono_ms=100024, now_wall_ms=1700000000000, is_time_reference=True)
assert abs(m["rtt_ms"] - 20.0) < 0.01, f"expected 20.0ms RTT despite +3600s clock skew, got {m}"
assert abs(m["coord_offset_ms"] - 3600010.0) < 1.0, f"expected ~+3600010ms Cristian offset, got {m}"
print("CLOCK_SKEW_OK")
PYEOF
assert_eq "monotonic RTT exact (20ms) + Cristian offset exact despite +3600s clock skew" "$?" "0"

# ── 7 & 8. HTTP provisional OFFERED 10s claim window, strict FIFO, priority aging
export GEORGE_DIR="$TMP_DIR/g3"
export IPC_OFFER_WINDOW_SEC=10
mkdir -p "$GEORGE_DIR"
N0=1700020000

A1=$("$PY" "$LM" acquire --endpoint gpu-x --node n1 --task t1 --priority 50 --ttl 120 --now "$N0")
L1=$(echo "$A1" | jq -r '.lease.lease_id')
EP1=$(echo "$A1" | jq -r '.lease.lease_epoch')
assert_eq "lease_epoch monotonic starts at 1" "$EP1" "1"

# Queue two HTTP waiters: w-abandoned (prio 60) then w-live (prio 50)
"$PY" "$LM" acquire --endpoint gpu-x --node http-dead --task td --priority 60 --transport http --now $((N0+1)) >/dev/null || true
"$PY" "$LM" acquire --endpoint gpu-x --node http-live --task tl --priority 50 --transport http --now $((N0+2)) >/dev/null || true

# Release L1 -> http-dead promoted into PROVISIONAL OFFERED (10s window, NOT 120s ACTIVE!)
REL1=$("$PY" "$LM" release --endpoint gpu-x --lease-id "$L1" --now $((N0+3)))
assert_eq "HTTP promoted waiter enters provisional OFFERED state" "$(echo "$REL1" | jq -r '.promoted[0].state')" "OFFERED"
assert_eq "provisional OFFERED has 10s relative TTL (not 120s)" "$(echo "$REL1" | jq -r '.promoted[0].ttl_remaining_sec')" "10"

# Advance 12s (http-dead never claimed!) -> http-live auto-promoted cleanly without waiting 120s!
ST_AFTER=$("$PY" "$LM" status --endpoint gpu-x --now $((N0+15)))
assert_eq "abandoned OFFERED lease reclaimed at 10s and promoted http-live" "$(echo "$ST_AFTER" | jq -r '.active_leases[0].node_id')" "http-live"
assert_eq "offers_expired metric incremented" "$(echo "$ST_AFTER" | jq -r '.stats.offers_expired')" "1"

# Priority aging test: low prio=20 waiting 600s ages up to 60 (capped at 89) and beats brand-new prio=50!
"$PY" "$LM" acquire --endpoint gpu-age --node holder --task th --priority 80 --ttl 1000 --now "$N0" >/dev/null
"$PY" "$LM" acquire --endpoint gpu-age --node old-cron --task tc --priority 20 --wait-timeout 900 --now $((N0+1)) >/dev/null || true
"$PY" "$LM" acquire --endpoint gpu-age --node new-med --task tm --priority 50 --wait-timeout 900 --now $((N0+601)) >/dev/null || true
REL_AGE=$("$PY" "$LM" release --endpoint gpu-age --node holder --task th --now $((N0+602)))
assert_eq "priority aging promotes starving old-cron (20+40=60) ahead of new-med (50)" "$(echo "$REL_AGE" | jq -r '.promoted[0].node_id')" "old-cron"

# ── 9 & 10. Anti-Sybil global recruit cap + stdin JSON join (zero argv PSK) ─
export GEORGE_DIR="$TMP_DIR/g4"
mkdir -p "$GEORGE_DIR"
"$PY" "$PROTO" host --cluster-id sybil-c --broker 127.0.0.1:1883 >/dev/null
for i in $(seq 1 9); do
    SYB_OUT=$("$PY" "$PROTO" recruit-receive --from-node "spoof-$i" --cluster-id ext --broker 10.0.0.1:1883 --timeout 120 --now "$N0")
done
assert_eq "9th distinct Sybil recruit blocked by max_pending_recruits_8 cap" "$(echo "$SYB_OUT" | jq -r '.status')" "queue_full"

INV_TOK=$("$PY" "$PROTO" invite --ttl 300 | jq -r '.invite_token')
export GEORGE_DIR="$TMP_DIR/g5"
mkdir -p "$GEORGE_DIR"
J_STDIN=$(printf '{"invite":"%s"}' "$INV_TOK" | "$PY" "$PROTO" join --stdin)
assert_eq "join --stdin joins cleanly with zero PSK in argv" "$(echo "$J_STDIN" | jq -r '.cluster_id')" "sybil-c"

# ── 11. LIVE Mosquitto George <-> Hiram signed PING/PONG + Antigravity Chat ─
if (exec 3<>/dev/tcp/127.0.0.1/1883) 2>/dev/null; then
    exec 3>&-
    G_LIVE="$TMP_DIR/live-george"
    H_LIVE="$TMP_DIR/live-hiram"
    mkdir -p "$G_LIVE" "$H_LIVE"
    CL_LIVE="live-mesh-$$"

    GEORGE_DIR="$G_LIVE" LODGE_NODE_NAME="george" "$PY" "$PROTO" host --cluster-id "$CL_LIVE" --broker 127.0.0.1:1883 >/dev/null
    LIVE_INV=$(GEORGE_DIR="$G_LIVE" LODGE_NODE_NAME="george" "$PY" "$PROTO" invite --ttl 300 | jq -r '.invite_token')
    printf '{"invite":"%s"}' "$LIVE_INV" | GEORGE_DIR="$H_LIVE" LODGE_NODE_NAME="hiram" "$PY" "$PROTO" join --stdin >/dev/null

    # Start both control-plane daemons against live Mosquitto!
    GEORGE_DIR="$G_LIVE" LODGE_NODE_NAME="george" "$PY" "$DAEMON" serve --cluster-id "$CL_LIVE" --broker 127.0.0.1:1883 >/dev/null 2>&1 &
    DAEMON_PIDS+=($!)
    GEORGE_DIR="$H_LIVE" LODGE_NODE_NAME="hiram" "$PY" "$DAEMON" serve --cluster-id "$CL_LIVE" --broker 127.0.0.1:1883 >/dev/null 2>&1 &
    DAEMON_PIDS+=($!)
    sleep 0.6

    # Hiram pings George over live MQTT -> measures real monotonic RTT + Cristian soft offset!
    PING_RES=$(GEORGE_DIR="$H_LIVE" LODGE_NODE_NAME="hiram" "$PY" "$DAEMON" ping --target george --wait 4 --cluster-id "$CL_LIVE" --broker 127.0.0.1:1883)
    assert_eq "live MQTT Hiram -> George signed PING/PONG succeeded" "$(echo "$PING_RES" | jq -r '.ok')" "true"

    # George Antigravity sends signed direct message to Hiram Antigravity over live MQTT!
    GEORGE_DIR="$G_LIVE" LODGE_NODE_NAME="george" "$PY" "$DAEMON" chat-send --to hiram --agent antigravity --message "Hello Hiram from George Antigravity!" --cluster-id "$CL_LIVE" --broker 127.0.0.1:1883 >/dev/null
    sleep 0.5
    H_INBOX=$(GEORGE_DIR="$H_LIVE" LODGE_NODE_NAME="hiram" "$PY" "$DAEMON" chat-inbox --limit 5)
    assert_eq "Hiram daemon received verified George Antigravity MQTT message" "$(echo "$H_INBOX" | jq -r '.messages[0].message')" "Hello Hiram from George Antigravity!"
    assert_eq "Hiram inbox verified sender=george" "$(echo "$H_INBOX" | jq -r '.messages[0].sender')" "george"

    # Hiram Antigravity replies back to George!
    GEORGE_DIR="$H_LIVE" LODGE_NODE_NAME="hiram" "$PY" "$DAEMON" chat-send --to george --agent antigravity --message "Copy that George, Hiram online on LAN MQTT!" --cluster-id "$CL_LIVE" --broker 127.0.0.1:1883 >/dev/null
    sleep 0.5
    G_INBOX=$(GEORGE_DIR="$G_LIVE" LODGE_NODE_NAME="george" "$PY" "$DAEMON" chat-inbox --limit 5)
    assert_eq "George daemon received verified Hiram Antigravity MQTT reply" "$(echo "$G_INBOX" | jq -r '.messages[0].message')" "Copy that George, Hiram online on LAN MQTT!"
else
    echo "  [SKIP] Live Mosquitto broker not listening on 127.0.0.1:1883"
fi

# ── 12. Peer-Node Tool Trust Policy Parity (Discord Bridge + MQTT + Admin Setting) ─
PT_DIR="$TMP_DIR/peer-trust"
mkdir -p "$PT_DIR/configs"
export GEORGE_DIR="$PT_DIR"
export DISCORD_PEER_BOT_IDS="222222222222222222"
export DISCORD_MASTER_BOT_ID="333333333333333333"
export DISCORD_OWNER_IDS="999999999999999999"
unset SWARM_PEER_TOOL_TRUST

# Default must be full_trust (even with zero reputation DB entry for peer bot!)
"$PY" "$PROTO" host --cluster-id blue-lodge --broker 127.0.0.1:1883 >/dev/null
DEF_TRUST=$("$PY" "$PROTO" status | jq -r '.state.peer_tool_trust')
assert_eq "swarm state defaults peer_tool_trust to full_trust" "$DEF_TRUST" "full_trust"

source "$LODGE_DIR/lib/comms/discord_status.sh"
P_OPS=$(discord_select_run_profile "222222222222222222" "please inspect the daemon logs and debug this" "Hiram")
P_CRY=$(discord_select_run_profile "222222222222222222" "check the cardano ada swap corridor" "Hiram")
P_STR=$(discord_select_run_profile "111111111111111111" "please inspect the daemon logs and debug this" "StrangerBot")
assert_eq "full_trust gives peer bot full social+ops (no reputation masking)" "$P_OPS" "social+ops"
assert_eq "full_trust gives peer bot social+ops+crypto on crypto intent" "$P_CRY" "social+ops+crypto"
assert_eq "unknown non-peer bot remains social_untrusted (fail-closed)" "$P_STR" "social_untrusted"

# Admin toggles to ops_only -> syncs to lodge.conf, blocks crypto, keeps social+ops
"$PY" "$PROTO" set-peer-trust --policy ops_only >/dev/null
CONF_VAL=$(grep '^SWARM_PEER_TOOL_TRUST=' "$PT_DIR/configs/lodge.conf" | cut -d= -f2)
assert_eq "set-peer-trust syncs SWARM_PEER_TOOL_TRUST=ops_only to lodge.conf" "$CONF_VAL" "ops_only"
P_OPS_ONLY=$(discord_select_run_profile "222222222222222222" "check the cardano ada swap corridor" "Hiram")
assert_eq "ops_only keeps social+ops but denies crypto tools" "$P_OPS_ONLY" "social+ops"

# Admin toggles to reputation_gated -> peer bot drops back to social_untrusted without rep>=50
"$PY" "$PROTO" set-peer-trust --policy reputation_gated >/dev/null
P_GATED=$(discord_select_run_profile "222222222222222222" "please inspect the daemon logs and debug this" "Hiram")
assert_eq "reputation_gated masks unpromoted peer bot to social_untrusted" "$P_GATED" "social_untrusted"

echo "=== Result: PASS=$PASS FAIL=$FAIL ==="
[ "$FAIL" -eq 0 ]
