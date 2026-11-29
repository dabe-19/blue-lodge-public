#!/bin/bash
# ── Test Suite: Thin-Client / Hybrid-Edge OpenAI-Compat Transport, Bearer Auth,
#               X-Lodge-* Priority FIFO Headers, Zero-Autostart & profile_mobile.sh ──
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMP_DIR="$(mktemp -d)"
MOCK_PID=""
trap 'if [ -n "$MOCK_PID" ]; then kill "$MOCK_PID" 2>/dev/null || true; fi; rm -rf "$TMP_DIR"' EXIT

export GEORGE_DIR="$TMP_DIR/.george"
export LODGE_DIR
export _LODGE_TESTING=1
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

echo "=== test_thin_client_transport.sh ==="

# 1. Start a 127.0.0.1 Bearer-authenticated mock OpenAI-compatible server
PORT_FILE="$TMP_DIR/port"
HDR_LOG="$TMP_DIR/headers.jsonl"
python3 - "$PORT_FILE" "$HDR_LOG" << 'PYEOF' &
import http.server, json, sys

port_file, hdr_log = sys.argv[1], sys.argv[2]

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def _record(self):
        with open(hdr_log, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "node_id": self.headers.get("X-Lodge-Node-Id", ""),
                "compute_class": self.headers.get("X-Lodge-Compute-Class", ""),
                "task_id": self.headers.get("X-Lodge-Task-Id", ""),
                "priority": self.headers.get("X-Lodge-Priority", ""),
                "lease_id": self.headers.get("X-Lodge-Lease-Id", ""),
            }) + "\n")
    def do_GET(self):
        self._record()
        if self.headers.get("Authorization") != "Bearer tok-sovereign-test-42":
            self.send_response(401)
            self.end_headers()
            return
        if self.path.endswith("/models"):
            body = json.dumps({"object": "list", "data": [{"id": "mock-cloud-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def do_POST(self):
        self._record()
        if self.headers.get("Authorization") != "Bearer tok-sovereign-test-42":
            self.send_response(401)
            self.end_headers()
            return
        ln = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(ln)
        req_obj = json.loads(raw.decode("utf-8"))
        assert req_obj.get("model") == "mock-cloud-model", f"missing model: {req_obj}"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b'data: {"choices":[{"delta":{"content":"HELLO_THIN_CLIENT"}}]}\n\n')
        self.wfile.write(b'data: [DONE]\n\n')

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open(port_file, "w") as f:
    f.write(str(srv.server_address[1]))
srv.serve_forever()
PYEOF
MOCK_PID=$!

for _ in $(seq 1 30); do
    [ -s "$PORT_FILE" ] && break
    sleep 0.1
done
MOCK_PORT=$(cat "$PORT_FILE")

# 2. Store Bearer token in 0600 keys.conf and test thin_client transport
printf 'MOCK_API_KEY="tok-sovereign-test-42"\n' > "$GEORGE_DIR/keys.conf"
chmod 600 "$GEORGE_DIR/keys.conf"

source "$LODGE_DIR/lib/core/llm.sh"

export LODGE_NODE_NAME="sbc-pi5"
export LODGE_COMPUTE_CLASS="thin_client"
export ACTIVE_ENDPOINT_KIND="cloud_api"
export ACTIVE_ENDPOINT_API_FORMAT="openai_compat"
export ACTIVE_ENDPOINT_AUTH_TYPE="bearer"
export ACTIVE_ENDPOINT_AUTH_SECRET_REF="MOCK_API_KEY"
export ACTIVE_ENDPOINT_MODEL="mock-cloud-model"
export ACTIVE_TASK_ID="task-thin-99"
export ACTIVE_TASK_PRIORITY="90"
export ACTIVE_LEASE_ID="ls-test-777"
export LLAMA_CPP_URL="http://127.0.0.1:${MOCK_PORT}/v1"
export LLAMA_CPP_SERVER_BIN="/nonexistent/llama-server"
_LLM_BACKEND_CACHE=""

# Verify _llm_endpoint_is_remote returns 0 (true)
if _llm_endpoint_is_remote; then
    echo "  [PASS] thin_client + cloud_api detected as remote (blocks local autostart)"
    PASS=$((PASS + 1))
else
    echo "  [FAIL] _llm_endpoint_is_remote returned false for thin_client"
    FAIL=$((FAIL + 1))
fi

# Verify URL normalization handles trailing /v1 cleanly
assert_eq "_llm_chat_url avoids /v1/v1 double path" "$(_llm_chat_url "$LLAMA_CPP_URL")" "http://127.0.0.1:${MOCK_PORT}/v1/chat/completions"

# Verify llm_ensure succeeds against authenticated /v1/models without launching llama-server
if llm_ensure; then
    echo "  [PASS] llm_ensure passed via Bearer-authenticated /v1/models"
    PASS=$((PASS + 1))
else
    echo "  [FAIL] llm_ensure failed on authenticated OpenAI-compat mock"
    FAIL=$((FAIL + 1))
fi

# Verify llm_generate streams tokens with Bearer auth via curl -K + X-Lodge-* headers
OUT=$(llm_generate "ping" "" 64 2>/dev/null)
if echo "$OUT" | grep -q "HELLO_THIN_CLIENT"; then
    echo "  [PASS] llm_generate received streamed OpenAI SSE content over Bearer auth"
    PASS=$((PASS + 1))
else
    echo "  [FAIL] llm_generate output unexpected: '$OUT'"
    FAIL=$((FAIL + 1))
fi

# Verify captured headers on mock server
LAST_HDR=$(tail -n 1 "$HDR_LOG")
assert_eq "Header Authorization Bearer sent via curl -K" "$(echo "$LAST_HDR" | jq -r '.auth')" "Bearer tok-sovereign-test-42"
assert_eq "Header X-Lodge-Node-Id sent" "$(echo "$LAST_HDR" | jq -r '.node_id')" "sbc-pi5"
assert_eq "Header X-Lodge-Compute-Class sent" "$(echo "$LAST_HDR" | jq -r '.compute_class')" "thin_client"
assert_eq "Header X-Lodge-Task-Id sent" "$(echo "$LAST_HDR" | jq -r '.task_id')" "task-thin-99"
assert_eq "Header X-Lodge-Priority sent" "$(echo "$LAST_HDR" | jq -r '.priority')" "90"
assert_eq "Header X-Lodge-Lease-Id sent" "$(echo "$LAST_HDR" | jq -r '.lease_id')" "ls-test-777"

# 3. Verify install/profile_mobile.sh non-interactive hybrid_edge mode
MOB_DIR="$TMP_DIR/mobile_hybrid"
mkdir -p "$MOB_DIR"
GEORGE_DIR="$MOB_DIR" NON_INTERACTIVE=1 MOBILE_SKIP_MODEL_DIR_SETUP=1 \
    MOBILE_MODE="hybrid" SWARM_NODE_ID="pixel-9" \
    SWARM_INFERENCE_URL="http://100.64.0.10:8080" \
    bash "$LODGE_DIR/install/profile_mobile.sh" >/dev/null

assert_eq "profile_mobile hybrid writes LODGE_COMPUTE_CLASS=hybrid_edge" \
    "$(grep '^LODGE_COMPUTE_CLASS=' "$MOB_DIR/configs/lodge.conf" | cut -d= -f2 | tr -d '"')" \
    "hybrid_edge"
assert_eq "profile_mobile hybrid registers edge-local + swarm-primary in endpoints.json" \
    "$(jq -r '.endpoints | keys | map(select(. == "edge-local" or . == "swarm-primary")) | sort | join(",")' "$MOB_DIR/endpoints.json")" \
    "edge-local,swarm-primary"

# 4. Verify install/profile_mobile.sh non-interactive swarm (thin_client) mode has NO broken pipe-delimited line
SW_DIR="$TMP_DIR/mobile_swarm"
mkdir -p "$SW_DIR"
GEORGE_DIR="$SW_DIR" NON_INTERACTIVE=1 MOBILE_SKIP_MODEL_DIR_SETUP=1 \
    MOBILE_MODE="swarm" SWARM_NODE_ID="pi5-thin" \
    SWARM_INFERENCE_URL="http://100.64.0.10:8080" \
    bash "$LODGE_DIR/install/profile_mobile.sh" >/dev/null

assert_eq "profile_mobile swarm writes LODGE_COMPUTE_CLASS=thin_client" \
    "$(grep '^LODGE_COMPUTE_CLASS=' "$SW_DIR/configs/lodge.conf" | cut -d= -f2 | tr -d '"')" \
    "thin_client"
if grep -q "swarm_inference|" "$SW_DIR/endpoints.conf" 2>/dev/null; then
    echo "  [FAIL] legacy pipe-delimited corruption still present in endpoints.conf"
    FAIL=$((FAIL + 1))
else
    echo "  [PASS] no pipe-delimited corruption in endpoints.conf"
    PASS=$((PASS + 1))
fi

echo "=== Result: PASS=$PASS FAIL=$FAIL ==="
[ "$FAIL" -eq 0 ]
