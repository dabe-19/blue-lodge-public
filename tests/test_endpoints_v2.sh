#!/bin/bash
# ── Test Suite: Multi-Endpoint Registry v2, 4-Class Node Hierarchy & Experiments ──
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

export GEORGE_DIR="$TMP_DIR/.george"
export LODGE_DIR
mkdir -p "$GEORGE_DIR/configs"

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

echo "=== test_endpoints_v2.sh ==="

# 1. Seed legacy endpoints.conf and verify auto-migration to endpoints.json v2
cat > "$GEORGE_DIR/endpoints.conf" << 'EOF'
TIER1_NAME="local-gpu"
TIER1_URL="http://127.0.0.1:8080"
TIER1_MODEL="qwen3.8-27b"
TIER1_CONTEXT="65536"
TIER1_HARDWARE="Dual GPU"
TIER1_ENABLED="1"
TIER2_NAME="lan-box"
TIER2_URL="http://192.168.1.40:8080"
TIER2_MODEL="gemma-4-e4b"
TIER2_CONTEXT="16384"
TIER2_ENABLED="1"
OBJECTIVE_INTERACTIVE="1,2"
OBJECTIVE_EVALUATOR="2:idle,1"
EOF

PY="python3"
[ -x "$LODGE_DIR/.venv/bin/python" ] && PY="$LODGE_DIR/.venv/bin/python"
STORE="$LODGE_DIR/lib/core/endpoints_store.py"

MIG=$("$PY" "$STORE" show)
assert_eq "auto-migrated schema_version=2" "$(echo "$MIG" | jq -r '.schema_version')" "2"
assert_eq "auto-migrated 2 endpoints" "$(echo "$MIG" | jq -r '.endpoints | length')" "2"

# 2. Verify 4-class node_profile including hybrid_edge
"$PY" "$STORE" node-profile --json '{"node_id":"phone-edge","compute_class":"hybrid_edge"}' >/dev/null
NP=$("$PY" "$STORE" show | jq -r '.node_profile.compute_class')
assert_eq "compute_class set to hybrid_edge" "$NP" "hybrid_edge"

# 3. Verify hybrid_edge split-tier routing (local E2B for quick_chat/triage, powerhouse for interactive/advisor, offline fallback)
"$PY" "$STORE" upsert --json '{"id":"edge-local","label":"Phone E2B","kind":"local_managed","tier_hint":0,"enabled":true,"url":"http://127.0.0.1:8080","model":"gemma-4-e2b","context_window":8192,"share_with_swarm":false}' >/dev/null
"$PY" "$STORE" upsert --json '{"id":"powerhouse","label":"LAN 27B","kind":"standalone_shared","tier_hint":1,"enabled":true,"url":"http://100.64.0.10:8080","model":"qwen3.8-27b","context_window":65536,"share_with_swarm":false}' >/dev/null
"$PY" "$STORE" hybrid-defaults --local "edge-local" --remote "powerhouse" >/dev/null

R_TRIAGE=$("$PY" "$STORE" resolve triage --no-idle-check | jq -r '.endpoint.id')
R_INTER=$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')
assert_eq "hybrid_edge routes triage to local E2B" "$R_TRIAGE" "edge-local"
assert_eq "hybrid_edge escalates interactive to upstream powerhouse" "$R_INTER" "powerhouse"

# Disable upstream powerhouse -> interactive MUST gracefully fall back to edge-local!
"$PY" "$STORE" upsert --json '{"id":"powerhouse","label":"LAN 27B","kind":"standalone_shared","tier_hint":1,"enabled":false,"url":"http://100.64.0.10:8080","model":"qwen3.8-27b","context_window":65536}' >/dev/null
R_OFFLINE=$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')
assert_eq "hybrid_edge falls back to edge-local when upstream offline" "$R_OFFLINE" "edge-local"

# Re-enable powerhouse
"$PY" "$STORE" upsert --json '{"id":"powerhouse","label":"LAN 27B","kind":"standalone_shared","tier_hint":1,"enabled":true,"url":"http://100.64.0.10:8080","model":"qwen3.8-27b","context_window":65536}' >/dev/null

# 4. Session Pin override & clear
"$PY" "$STORE" pin "edge-local" >/dev/null
R_PINNED=$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')
assert_eq "session pin overrides objective resolution" "$R_PINNED" "edge-local"
"$PY" "$STORE" pin >/dev/null
R_UNPIN=$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')
assert_eq "clearing session pin restores powerhouse resolution" "$R_UNPIN" "powerhouse"

# 5. Experiment Profiles & 1-click Rollback
"$PY" "$STORE" exp-save "baseline-split" --label "E2B local + 27B heavy" >/dev/null
"$PY" "$STORE" objectives --json '{"interactive":["edge-local"]}' >/dev/null
assert_eq "modified interactive to edge-local" "$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')" "edge-local"
"$PY" "$STORE" exp-activate "baseline-split" >/dev/null
assert_eq "exp-activate restores baseline-split" "$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')" "powerhouse"
"$PY" "$STORE" exp-rollback >/dev/null
assert_eq "exp-rollback restores pre-activation routing" "$("$PY" "$STORE" resolve interactive --no-idle-check | jq -r '.endpoint.id')" "edge-local"

# 6. Secret isolation (0600 keys.conf, write-only, never printed in show or secret-refs)
printf 'super-secret-token-xyz-999\n' | "$PY" "$STORE" save-secret "TEST_CLOUD_KEY" >/dev/null
KEY_MODE=$(stat -c '%a' "$GEORGE_DIR/keys.conf")
assert_eq "keys.conf has mode 600" "$KEY_MODE" "600"
REFS=$("$PY" "$STORE" secret-refs)
if echo "$REFS" | grep -q "TEST_CLOUD_KEY" && ! echo "$REFS" | grep -q "super-secret-token"; then
    echo "  [PASS] secret-refs exposes key name only, never value"
    PASS=$((PASS + 1))
else
    echo "  [FAIL] secret-refs leaked or missed key"
    FAIL=$((FAIL + 1))
fi

# 7. Swarm manifest excludes localhost, non-shared endpoints, and secrets
MANIFEST=$("$PY" "$STORE" swarm-manifest)
if echo "$MANIFEST" | grep -q "127.0.0.1" || echo "$MANIFEST" | grep -q "super-secret"; then
    echo "  [FAIL] swarm-manifest leaked localhost or secret"
    FAIL=$((FAIL + 1))
else
    echo "  [PASS] swarm-manifest excludes localhost, unshared edge-local, and secrets"
    PASS=$((PASS + 1))
fi

# 8. Peer endpoint registration & clean eviction
"$PY" "$STORE" peer-register "hiram" --json '[{"id":"hiram-rtx","url":"http://100.64.0.22:8080","model":"qwen3.8-27b","context_window":65536}]' >/dev/null
HAS_PEER=$("$PY" "$STORE" show | jq -r 'if .endpoints["peer:hiram:hiram-rtx"] then 1 else 0 end')
assert_eq "peer-register adds ephemeral peer endpoint" "$HAS_PEER" "1"
"$PY" "$STORE" peer-evict "hiram" >/dev/null
GONE_PEER=$("$PY" "$STORE" show | jq -r 'if .endpoints["peer:hiram:hiram-rtx"] then 1 else 0 end')
assert_eq "peer-evict removes ephemeral peer endpoint" "$GONE_PEER" "0"

echo "=== Result: PASS=$PASS FAIL=$FAIL ==="
[ "$FAIL" -eq 0 ]
