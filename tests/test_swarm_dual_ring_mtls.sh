#!/bin/bash
# Unit & Integration Tests for Blue Lodge Swarm v2.3:
# Dual-Ring Topology, Automated Swarm CA + CSR mTLS, 8B+2B Addressing,
# Blended Tier+Latency Dense Ranking, and Proportional FIFO Priority Scaling.
set -euo pipefail

LODGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); echo "  [PASS] $1"; }
fail() { FAIL=$((FAIL + 1)); echo "  [FAIL] $1"; }
assert_eq() {
    local got="$1" exp="$2" msg="$3"
    if [ "$got" = "$exp" ]; then pass "$msg"; else fail "$msg (got='$got', exp='$exp')"; fi
}

echo "=== test_swarm_dual_ring_mtls.sh ==="

TMP_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/lodge-swarm-v23.XXXXXX")
trap 'rm -rf "$TMP_ROOT"' EXIT

# ── 1. Automated Swarm CA, Key-Never-Leaves-Node CSR & CRL Revocation ───────
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, subprocess, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gd_g = os.path.join(tmp_root, "george_ca")
gd_h = os.path.join(tmp_root, "hiram_ca")
os.makedirs(gd_g, exist_ok=True)
os.makedirs(gd_h, exist_ok=True)

def run_ca(gdir, *args, stdin_data=None, expect_ok=True):
    env = dict(os.environ, LODGE_DIR=lodge_dir, GEORGE_DIR=gdir)
    r = subprocess.run(
        [sys.executable, os.path.join(lodge_dir, "lib/agents/swarm_ca.py"), *args],
        input=stdin_data, text=True, capture_output=True, env=env,
    )
    if expect_ok:
        assert r.returncode == 0, f"cmd={args} rc={r.returncode} out={r.stdout} err={r.stderr}"
        return json.loads(r.stdout)
    assert r.returncode != 0, f"expected failure for {args}, got rc=0 out={r.stdout}"
    return r.stderr

ca = run_ca(gd_g, "init-ca", "--cn", "BlueLodge-Unit-CA")
assert ca["status"] == "created"
assert len(ca["ca_sha256_pin"]) == 64
ca_key_mode = oct(os.stat(os.path.join(gd_g, "certs/swarm/ca/ca.key")).st_mode & 0o777)
assert ca_key_mode == "0o600", f"ca.key must be 0600, got {ca_key_mode}"

brk = run_ca(gd_g, "issue-broker", "--san", "IP:127.0.0.1")
assert "IP:127.0.0.1" in brk["sans"]

ring_id = "A3F10C22"
loc = run_ca(gd_g, "issue-local-client", "--node-id", "george", "--ring-id", ring_id, "--ring-slug", "george-lodge")
assert loc["addr"].startswith(ring_id + ":")

tok = run_ca(gd_g, "mint-enroll-token", "--ring-id", ring_id, "--ring-slug", "george-lodge", "--for-node", "hiram", "--ttl", "300")
# Hiram generates key+CSR inside gd_h (private key NEVER leaves gd_h)
csr = run_ca(gd_h, "gen-csr", "--node-id", "hiram", "--ring-id", ring_id)
h_key_mode = oct(os.stat(csr["key_file"]).st_mode & 0o777)
assert h_key_mode == "0o600", f"client.key must be 0600, got {h_key_mode}"

# Wrong-node binding rejected
run_ca(gd_g, "enroll-csr", "--stdin", stdin_data=json.dumps({
    "one_time_token": tok["one_time_token"], "csr_pem": csr["csr_pem"], "node_id": "rogue",
}), expect_ok=False)

# Correct node enrolls cleanly (case-insensitive for_node match: token bound to 'hiram' accepts 'Hiram'!)
csr_cap = run_ca(gd_h, "gen-csr", "--node-id", "Hiram", "--ring-id", ring_id)
enr = run_ca(gd_g, "enroll-csr", "--stdin", stdin_data=json.dumps({
    "one_time_token": tok["one_time_token"], "csr_pem": csr_cap["csr_pem"], "node_id": "Hiram", "compute_class": "full_compute",
}))
assert enr["addr"] != loc["addr"], "Distinct nodes must get distinct 8B addresses"
# Verify SAN URI inside signed cert
x509_txt = subprocess.check_output(["openssl", "x509", "-noout", "-text"], input=enr["client_cert_pem"], text=True)
assert f"URI:urn:blue-lodge:addr:{enr['addr']}" in x509_txt

# Token replay rejected (single-use burned!)
run_ca(gd_g, "enroll-csr", "--stdin", stdin_data=json.dumps({
    "one_time_token": tok["one_time_token"], "csr_pem": csr_cap["csr_pem"], "node_id": "Hiram",
}), expect_ok=False)

# Revoke hiram (case-insensitive) -> serial present in CRL and removed from ACL
rev = run_ca(gd_g, "revoke", "--node-id", "hiram")
assert enr["serial"] in rev["revoked"]
crl_txt = subprocess.check_output(["openssl", "crl", "-in", rev["crl_pem"], "-noout", "-text"], text=True)
assert enr["serial"].upper() in crl_txt.upper()
acl_txt = open(os.path.join(gd_g, "certs/swarm/mosquitto/acl.conf"), encoding="utf-8").read()
assert "user george" in acl_txt and "user Hiram" not in acl_txt and "user hiram" not in acl_txt
print("PKI_OK")
PY
if [ $? -eq 0 ]; then pass "Swarm CA init, 0600 keys, CSR enrollment, SAN URI, single-use burn, CRL revoke & ACL sync"; else fail "Swarm CA PKI"; fi

# ── 2. 8B+2B Codecs, 10B Binary Wire Prefix, HMAC Binding & hop_ttl == 0 Drop ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = os.path.join(tmp_root, "codecs")
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp

rid = sp.derive_ring_id("PUBKEY_GEORGE", "george-lodge")
nid = sp.derive_node_id_hex("PUBKEY_HIRAM")
addr = sp.format_addr(rid, nid)
assert len(rid) == 8 and len(nid) == 8
raw_addr = sp.pack_addr_bytes(rid, nid)
assert len(raw_addr) == 8
assert sp.unpack_addr_bytes(raw_addr) == (rid, nid)

# QoS tag pack/unpack + rank saturation at 15 (0xF)
qtag = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE | sp.REL_FLAG_PINNED, 3)
qdec = sp.decode_qos_tag(qtag)
assert qdec["tier"] == "full_compute" and qdec["rank"] == 2 and qdec["subordinate"] and qdec["pinned"] and qdec["hop_ttl"] == 3
qsat = sp.decode_qos_tag(sp.encode_qos_tag("thin_client", 25, 0, 1))
assert qsat["rank"] == 15 and qsat["tier"] == "thin_client"

# 10-byte raw binary wire prefix
wire = sp.pack_wire_prefix(addr, qtag)
assert len(wire) == 10
u_addr, u_qos = sp.unpack_wire_prefix(wire)
assert u_addr == addr and u_qos["tag"] == qtag

# hop_ttl decrement 3 -> 2 -> 1 -> 0 -> 0
t2, h2 = sp.decrement_hop_ttl(qtag); assert h2 == 2
t1, h1 = sp.decrement_hop_ttl(t2); assert h1 == 1
t0, h0 = sp.decrement_hop_ttl(t1); assert h0 == 0
t0b, h0b = sp.decrement_hop_ttl(t0); assert h0b == 0

# Per-ring PSK HMAC binding + ring mismatch + addr mismatch + hop_ttl==0 drop
sp.save_ring_psk(rid, "a" * 64)
topic = f"bl/{rid}/agent/chat"
f_ok = sp.sign_frame({"message": "hello"}, topic=topic, ring_id=rid, addr=addr, qos_tag=qtag)
ok, rsn = sp.verify_frame(f_ok, expected_topic=topic, expected_ring_id=rid, check_replay=False)
assert ok and rsn == "ok", f"expected ok, got {ok} {rsn}"

# Wrong ring_id rejected
ok2, rsn2 = sp.verify_frame(f_ok, expected_topic=topic, expected_ring_id="DEADBEEF", check_replay=False)
assert not ok2 and rsn2 == "ring_id_mismatch", f"got {ok2} {rsn2}"

# Tampered qos_tag breaks HMAC
f_tamper = dict(f_ok); f_tamper["qos_tag"] = t2
ok3, rsn3 = sp.verify_frame(f_tamper, expected_topic=topic, expected_ring_id=rid, check_replay=False)
assert not ok3 and rsn3 == "bad_hmac", f"got {ok3} {rsn3}"

# Signed frame with hop_ttl == 0 MUST be dropped (cycle prevention!)
f_zero = sp.sign_frame({"message": "loop"}, topic=topic, ring_id=rid, addr=addr, qos_tag=t0)
ok4, rsn4 = sp.verify_frame(f_zero, expected_topic=topic, expected_ring_id=rid, check_replay=False)
assert not ok4 and rsn4 == "hop_ttl_exhausted", f"got {ok4} {rsn4}"
print("CODECS_OK")
PY
if [ $? -eq 0 ]; then pass "8B+2B codecs, 10B binary prefix, per-ring HMAC binding & hop_ttl==0 cycle drop"; else fail "8B+2B codecs"; fi

# ── 3. Dual-Ring Schema v2->v3 Migration, memberships[K=8] Cap & Multiplexing ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "dualring")
os.makedirs(os.path.join(gdir, "swarm"), exist_ok=True)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp
import swarm_daemon as sd

# Write legacy v2 state.json and verify transparent v3 migration
with open(os.path.join(gdir, "swarm/state.json"), "w", encoding="utf-8") as f:
    json.dump({
        "schema_version": 2, "node_id": "george", "role": "coordinator",
        "cluster_id": "george-lodge", "coordinator_id": "george",
        "broker": "tls://127.0.0.1:8883", "tls_mode": "mtls",
    }, f)
st = sp.load_swarm_state()
assert st["schema_version"] == 3
assert st["own_ring"]["slug"] == "george-lodge" and len(st["own_ring"]["ring_id"]) == 8

# Host own_ring + join foreign ring symmetrically without losing coordinator role
st = sp.host_swarm("george-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="11111111")
assert st["own_ring"]["ring_id"] == "11111111"
# Ensure state.json never stores raw PSK
raw_st_txt = open(os.path.join(gdir, "swarm/state.json"), encoding="utf-8").read()
assert sp.get_ring_psk("11111111") not in raw_st_txt

# Add 8 foreign memberships (pin ring #1 so it's immune, make ring #2 oldest unpinned)
for i in range(1, 9):
    rid = f"2222220{i}"
    sp.add_membership(
        ring_id=rid, slug=f"ring-{i}", broker_url="tls://127.0.0.1:8883",
        master_node=f"node-{i}", tls_mode="mtls", psk=f"{i:064x}",
        pinned=(i == 1), now=1000 + i * 10,
    )
# Verify multiplexing: own_ring + 8 memberships all on tls://127.0.0.1:8883 -> 1 connection group!
active_rings = sd.collect_active_rings()
assert len(active_rings) == 9
groups = sd.group_rings_by_connection(active_rings)
assert len(groups) == 1, f"Expected 1 multiplexed connection, got {len(groups)}"

# Adding 9th membership on a DIFFERENT broker evicts oldest unpinned (22222202), keeps pinned (22222201)!
res9 = sp.add_membership(
    ring_id="33333333", slug="wan-ring", broker_url="tls://wan.example:8883",
    master_node="wan-node", tls_mode="mtls", psk="f" * 64, now=2000,
)
assert res9["evicted_ring_id"] == "22222202", f"Expected eviction of 22222202, got {res9}"
assert res9["total_memberships"] == 8
rings_now = sp.list_rings()
mem_ids = {m["ring_id"] for m in rings_now["memberships"]}
assert "22222201" in mem_ids and "22222202" not in mem_ids and "33333333" in mem_ids
# Now two distinct brokers -> 2 connection groups
groups2 = sd.group_rings_by_connection(sd.collect_active_rings())
assert len(groups2) == 2, f"Expected 2 connection groups, got {len(groups2)}"
print("DUALRING_OK")
PY
if [ $? -eq 0 ]; then pass "v2->v3 auto-migration, memberships[K=8] eviction with pin immunity & connection multiplexing"; else fail "Dual-Ring state"; fi

# ── 4. Blended Tier + Effective Latency Dense Ranking (Partial Ring + Hysteresis) ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = os.path.join(tmp_root, "ranking")
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp

sp.host_swarm("george-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="AAAA1111")

# Partial ring: Master + 1 full_compute + 1 thin_client (no middle tiers) -> dense ranks 1, 2, 3!
sp.upsert_peer({"node_id": "hiram", "compute_class": "full_compute", "ewma_rtt_ms": 20.0}, now=1000)
sp.upsert_peer({"node_id": "pi-zero", "compute_class": "thin_client", "ewma_rtt_ms": 5.0}, now=1000)
r1 = sp.compute_own_ring_ranks(now=1000)
assert [x["rank"] for x in r1] == [1, 2, 3], f"Expected dense [1,2,3], got {r1}"
assert [x["node_id"] for x in r1] == ["george", "hiram", "pi-zero"]
assert r1[1]["composite_score"] == 98.0  # 100 - 20/10
assert r1[2]["composite_score"] == 24.5  # 25 - 5/10

# Add second full_compute peer (faster by only 5ms: 15ms vs 20ms) within dwell window -> NO flap!
sp.upsert_peer({"node_id": "atlas", "compute_class": "full_compute", "ewma_rtt_ms": 15.0}, now=1010)
r2 = sp.compute_own_ring_ranks(now=1010)
assert [x["node_id"] for x in r2] == ["george", "hiram", "atlas", "pi-zero"], f"Dwell should hold hiram at #2: {r2}"

# After 60s dwell (t=1070), 15ms vs 20ms is 25% improvement -> atlas overtakes hiram cleanly!
r3 = sp.compute_own_ring_ranks(now=1070)
assert [x["node_id"] for x in r3] == ["george", "atlas", "hiram", "pi-zero"], f"After dwell + 25% gain atlas should be #2: {r3}"
assert [x["rank"] for x in r3] == [1, 2, 3, 4]

# Timeout rate penalty degrades atlas (eff_rtt = 15 * (1 + 2*0.5) = 30 -> score 97 vs hiram 98)
sp.upsert_peer({"node_id": "atlas", "compute_class": "full_compute", "ewma_rtt_ms": 15.0, "timeout_rate": 0.5}, now=1200)
# 15ms->30ms gives hiram 98 vs atlas 97; 10ms difference = 33% better RTT after 60s dwell -> hiram reclaims #2!
r4 = sp.compute_own_ring_ranks(now=1200)
assert [x["node_id"] for x in r4] == ["george", "hiram", "atlas", "pi-zero"], f"Timeout penalty should demote atlas: {r4}"
print("RANKING_OK")
PY
if [ $? -eq 0 ]; then pass "Blended tier+latency dense ranking (partial ring, 60s dwell, 20%/1.5pt hysteresis, timeout penalty)"; else fail "Blended ranking"; fi

# ── 5. Hierarchical Proportional FIFO Priority Scaling, Caps & Symmetric Peering ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "fifo_scale")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
sys.path.insert(0, os.path.join(lodge_dir, "lib/ipc"))
import swarm_protocol as sp
import lease_manager as lm

# George hosts own_ring=AAAA1111 AND symmetrically joins Hiram's ring=BBBB2222
sp.host_swarm("george-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="AAAA1111")
sp.add_membership(ring_id="BBBB2222", slug="hiram-lodge", broker_url="tls://127.0.0.1:8883", master_node="hiram", psk="b"*64)

# Verify rank_factor math
assert lm.rank_factor(1) == 1.0
assert lm.rank_factor(2) == 1.0
assert lm.rank_factor(7) == 0.9
assert lm.rank_factor(16) == 0.72
assert lm.rank_factor(20) == 0.70

# Verify scaling formulas
s_human = lm.resolve_scaled_priority(95, transport="local", node_id="george", ring_id="AAAA1111")
assert s_human["relationship"] == "local_human" and s_human["scaled_priority"] == 95
s_local = lm.resolve_scaled_priority(80, transport="local", node_id="george", ring_id="AAAA1111")
assert s_local["relationship"] == "local_lodge" and s_local["scaled_priority"] == 80 and s_local["aging_cap"] == 89
s_sub2 = lm.resolve_scaled_priority(80, transport="http", node_id="hiram", ring_id="AAAA1111", sender_rank=2)
assert s_sub2["relationship"] == "subordinate" and s_sub2["scaled_priority"] == 60 and s_sub2["aging_cap"] == 79
s_sub7 = lm.resolve_scaled_priority(80, transport="http", node_id="hiram", ring_id="AAAA1111", sender_rank=7)
assert s_sub7["scaled_priority"] == 54  # round(80 * 0.75 * 0.90)
# Symmetric peering disambiguation: same node hiram, but via foreign ring BBBB2222 -> 0.60x!
s_for2 = lm.resolve_scaled_priority(80, transport="http", node_id="hiram", ring_id="BBBB2222", sender_rank=2)
assert s_for2["relationship"] == "foreign" and s_for2["scaled_priority"] == 48 and s_for2["aging_cap"] == 69

# Fail-closed UNKNOWN_RING and HOP_TTL_EXHAUSTED
rej_unk = lm.acquire_lease("slot_0", node_id="rogue", task_id="t0", priority=80, transport="http", ring_id="DEADBEEF", now=1000)
assert not rej_unk["granted"] and rej_unk["decision"] == "UNKNOWN_RING"
rej_ttl = lm.acquire_lease("slot_0", node_id="hiram", task_id="t0b", priority=80, transport="http", swarm_addr="AAAA1111:12345678", qos_tag="1220", now=1000)
assert not rej_ttl["granted"] and rej_ttl["decision"] == "HOP_TTL_EXHAUSTED"

# Live queue ordering: Occupy slot_0 with active holder, enqueue Foreign(80->48), Subordinate(80->60), LocalLodge(80->80)
h = lm.acquire_lease("slot_0", node_id="george", task_id="holder", priority=50, transport="local", now=1000)
assert h["granted"]
q_for = lm.acquire_lease("slot_0", node_id="hiram", task_id="t-foreign", priority=80, transport="mqtt", ring_id="BBBB2222", sender_rank=2, wait_timeout_sec=900, now=1001)
q_sub = lm.acquire_lease("slot_0", node_id="hiram", task_id="t-sub", priority=80, transport="mqtt", ring_id="AAAA1111", sender_rank=2, wait_timeout_sec=900, now=1002)
q_loc = lm.acquire_lease("slot_0", node_id="george", task_id="t-local", priority=80, transport="local", ring_id="AAAA1111", wait_timeout_sec=900, now=1003)
q_cron = lm.acquire_lease("slot_0", node_id="george", task_id="t-cron", priority=20, transport="local", ring_id="AAAA1111", wait_timeout_sec=900, now=1004)
assert q_loc["queue_position"] == 1
assert q_sub["scaled_priority"] == 60 and q_for["scaled_priority"] == 48 and q_cron["scaled_priority"] == 20

# Verify exact final priority order: LocalLodge(80) > Subordinate(60) > Foreign(48) > LocalCron(20)!
st = lm.get_status("slot_0", now=1005)
assert [w["task_id"] for w in st["waiters"]] == ["t-local", "t-sub", "t-foreign", "t-cron"], f"Bad order: {st['waiters']}"
for w in st["waiters"]:
    eff_600 = lm._effective_waiter_priority(w, 1605)
    if w["task_id"] == "t-foreign":
        assert eff_600 == 69, f"foreign cap 69 failed: {eff_600}"
    elif w["task_id"] == "t-sub":
        assert eff_600 == 79, f"subordinate cap 79 failed: {eff_600}"
    elif w["task_id"] == "t-local":
        assert eff_600 == 89, f"local cap 89 failed: {eff_600}"

# Local Human (prio=95) immediately preempts active holder with BACKPRESSURE!
hum = lm.acquire_lease("slot_0", node_id="george", task_id="human-chat", priority=95, transport="local", ring_id="AAAA1111", now=1010)
assert hum["granted"] and len(hum.get("preempted_leases", [])) == 1
assert lm.get_status("slot_0", now=1010)["status"] == "BACKPRESSURE"
print("FIFO_SCALE_OK")
PY
if [ $? -eq 0 ]; then pass "Proportional FIFO priority scaling (1.0x/0.75x/0.60x*rank_factor), aging caps (89/79/69), fail-closed UNKNOWN_RING & symmetric peering"; else fail "Proportional FIFO scaling"; fi

# ── 6. Static Frontend Security Check (Zero innerHTML / alert / confirm) ────
if grep -vE '^\s*//' "$LODGE_DIR/web/static/js/fabric.js" | grep -nE "innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\s*\(|\balert\s*\(|\bconfirm\s*\(|\bprompt\s*\("; then
    fail "fabric.js contains forbidden unsafe DOM/dialog sink"
else
    pass "fabric.js verified 100% pure DOM (zero innerHTML/eval/alert/confirm/prompt)"
fi

# ── 7. Compute Telemetry, Case-Insensitive Resolution & Smart Delegation Picks ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "telemetry_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp
import swarm_daemon as sd

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
ct = sd.collect_compute_telemetry(force=True)
assert isinstance(ct.get("cpu_cores"), int) and ct["cpu_cores"] >= 1
assert "gpu_summary" in ct and "estimated_tok_per_sec" in ct and "speed_tier" in ct
assert os.path.isfile(os.path.join(gdir, "swarm", "self_telemetry.json"))

# Register two peers: Hiram (faster GPU, idle, 12ms) and pi-zero (CPU-only, 3ms RTT)
sp.upsert_peer({
    "node_id": "Hiram",
    "compute_class": "full_compute",
    "ewma_rtt_ms": 12.0,
    "compute_telemetry": {
        "compute_class": "full_compute",
        "gpu_summary": "RTX 4090 (24GB)",
        "vram_gb": 24.0,
        "active_model": "qwen3-14b",
        "tok_per_sec": 85.0,
        "estimated_tok_per_sec": 85.0,
        "speed_tier": "ultra",
        "web_search_ready": True,
    },
})
sp.upsert_peer({
    "node_id": "pi-zero",
    "compute_class": "thin_client",
    "ewma_rtt_ms": 3.0,
    "compute_telemetry": {
        "compute_class": "thin_client",
        "gpu_summary": "CPU-only",
        "vram_gb": 0.0,
        "estimated_tok_per_sec": 0.0,
        "speed_tier": "relay_only",
        "web_search_ready": True,
    },
})

# Case-insensitive canonical peer lookup
assert sp.resolve_peer_canonical_id("hiram") == "Hiram"
assert sp.resolve_peer_canonical_id("HIRAM") == "Hiram"

summary = sd.summarize_peers_and_recommendations()
assert summary["recommended_heavy_peer"] == "Hiram", f"Expected Hiram for heavy, got {summary}"
assert summary["recommended_quick_peer"] == "pi-zero", f"Expected pi-zero (3ms) for quick web search, got {summary}"
assert "Hiram" in summary["routing_hint"]
print("TELEMETRY_AND_SMART_ROUTING_OK")
PY
if [ $? -eq 0 ]; then pass "Compute telemetry collection, case-insensitive peer resolution & smart delegation picks"; else fail "Compute telemetry & smart routing"; fi

# ── 8. Inbound Task Executor (web_search, hop_ttl==0 cycle drop, peer_tool_trust gate) ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys, time
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "task_exec_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "Hiram"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp
import swarm_daemon as sd

sp.host_swarm("hiram-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="C6D3C88F")
psk = sp.get_ring_psk("C6D3C88F")
topic = "bl/C6D3C88F/task/req/Hiram"
addr = sp.format_addr("C6D3C88F", sp.derive_node_id_hex("george"))

# 8a. hop_ttl == 0 must be dropped immediately before worker runs
qos_zero = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=0)
f_zero = sp.sign_frame(
    {"type": "task_req", "task_id": "web_loop_0", "kind": "web_search", "query": "loop test"},
    psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos_zero,
)
res_zero = sd.handle_inbound_message(topic, json.dumps(f_zero), cluster_id="hiram-lodge", self_node="Hiram")
assert res_zero.get("rejected") and res_zero.get("reason") == "hop_ttl_exhausted", f"Expected hop_ttl_exhausted, got {res_zero}"

# 8b. Capture published task/result frames via monkeypatch (no broker needed for deterministic unit test)
published = []
def _fake_pub(pub_topic, payload_obj, **kwargs):
    published.append((pub_topic, dict(payload_obj)))
    return True, payload_obj

def _fake_search(query, max_results=5):
    return {"ok": True, "provider": "mock_searxng", "count": 1, "results": [{"title": "Hit", "url": "https://example.org", "snippet": query}], "formatted": f"[1] Hit\n    https://example.org\n    {query}"}

orig_pub = sd.mqtt_publish_signed
orig_search = sd._run_local_web_search
sd.mqtt_publish_signed = _fake_pub
sd._run_local_web_search = _fake_search
try:
    # Allowed under full_trust
    qos_ok = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)
    f_ok = sp.sign_frame(
        {"type": "task_req", "task_id": "web_ok_1", "kind": "web_search", "query": "cardano epoch"},
        psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos_ok,
    )
    r_ok = sd.handle_inbound_message(topic, json.dumps(f_ok), cluster_id="hiram-lodge", self_node="Hiram")
    assert r_ok.get("handled") and r_ok.get("task_id") == "web_ok_1"
    for _ in range(30):
        if len(published) >= 1:
            break
        time.sleep(0.05)
    assert len(published) == 1
    p_topic, p_body = published[0]
    assert p_topic == "bl/C6D3C88F/task/result/george/web_ok_1", f"Bad reply topic: {p_topic}"
    assert p_body["ok"] is True and p_body["executor"] == "Hiram" and "cardano epoch" in p_body["output"]

    # Denied under reputation_gated
    sp.set_peer_tool_trust("reputation_gated")
    f_deny = sp.sign_frame(
        {"type": "task_req", "task_id": "web_deny_2", "kind": "web_search", "query": "blocked"},
        psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos_ok,
    )
    r_deny = sd.handle_inbound_message(topic, json.dumps(f_deny), cluster_id="hiram-lodge", self_node="Hiram")
    assert r_deny.get("handled")
    for _ in range(30):
        if len(published) >= 2:
            break
        time.sleep(0.05)
    assert len(published) == 2
    _, d_body = published[1]
    assert d_body["ok"] is False and "peer_tool_trust_denied" in d_body["error"], f"Expected trust denial, got {d_body}"
finally:
    sd.mqtt_publish_signed = orig_pub
    sd._run_local_web_search = orig_search
print("INBOUND_TASK_EXECUTOR_OK")
PY
if [ $? -eq 0 ]; then pass "Inbound task/req executor (web_search reply, hop_ttl==0 drop, peer_tool_trust denial)"; else fail "Inbound task/req executor"; fi

# ── 9. Mobile-Compatible Bash ReAct Tools (Schemas, Security Isolation & Dispatch) ─
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"
TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/bash_tools_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
export LODGE_NODE_NAME="george"
mkdir -p "$GEORGE_DIR/cache"

# Validate schemas JSON and create an OLD stale merged_tools.json cache to verify mtime invalidation!
jq -e 'type == "array" and length > 50' "$LODGE_DIR/data/schemas/native_tools.json" >/dev/null
echo '[]' > "$GEORGE_DIR/cache/merged_tools.json"
touch -d "2020-01-01 00:00:00" "$GEORGE_DIR/cache/merged_tools.json"

source "$LODGE_DIR/lib/tools/native_tools.sh"

# Verify all 4 swarm_* schemas present in social+ops and default
for prof in social social+ops default swarm; do
    sc=$(native_tools_resolve_profile "$prof")
    for tname in swarm_peers swarm_web_search swarm_delegate_task swarm_message; do
        echo "$sc" | jq -e --arg n "$tname" 'any(.[]; .function.name == $n)' >/dev/null || {
            echo "MISSING $tname in profile $prof" >&2
            exit 1
        }
    done
done

# Verify ALL 4 swarm_* tools are strictly EXCLUDED from social_untrusted!
untrusted_sc=$(native_tools_resolve_profile "social_untrusted")
for tname in swarm_peers swarm_web_search swarm_delegate_task swarm_message; do
    if echo "$untrusted_sc" | jq -e --arg n "$tname" 'any(.[]; .function.name == $n)' >/dev/null; then
        echo "SECURITY VIOLATION: $tname leaked into social_untrusted!" >&2
        exit 1
    fi
done

# Verify live Bash dispatch of swarm_peers succeeds cleanly
res=$(execute_native_tool "swarm_peers" "{}")
echo "$res" | jq -e '.exit_code == 0 and (.content | contains("SOVEREIGN SWARM PEERS"))' >/dev/null || {
    echo "swarm_peers dispatch failed: $res" >&2
    exit 1
}
echo "BASH_REACT_TOOLS_OK"
BASH
if [ $? -eq 0 ]; then pass "Mobile-compatible Bash ReAct tools (4 swarm_* schemas, stale-cache fix, social_untrusted isolation, live dispatch)"; else fail "Bash ReAct tools"; fi

# ── 10. Milestone Tool Masking Preserves swarm_* + Comment-Only bash_exec Guard ─
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"
TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/react_guard_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
export LODGE_NODE_NAME="Hiram"
mkdir -p "$GEORGE_DIR/workspaces/s1"
export AGENT_ACTIVE_SESSION_DIR="$GEORGE_DIR/workspaces/s1"

source "$LODGE_DIR/lib/tools/native_tools.sh"
source "$LODGE_DIR/lib/core/react.sh"

# 10a. _react_scope_tools_for_step MUST preserve all 4 swarm_* tools during research/query/synthesis/discord steps!
full_sc=$(native_tools_resolve_profile "social+ops" "Check swarm_peers to compare your speed with Hiram")
echo "$full_sc" > "$AGENT_ACTIVE_SESSION_DIR/active_tools.json"
for step_txt in \
    "Step 1: Query swarm_peers to compare current operational speed and latency metrics against Hiram" \
    "Step 2: Synthesize final deliverable and respond to operator" \
    "Step 3: Edit code and patch file"; do
    scoped=$(_react_scope_tools_for_step "$full_sc" "$step_txt" 1)
    for tname in swarm_peers swarm_web_search swarm_delegate_task swarm_message; do
        echo "$scoped" | jq -e --arg n "$tname" 'any(.[]; .function.name == $n)' >/dev/null || {
            echo "MASKING BUG: $tname stripped on step '$step_txt'" >&2
            exit 1
        }
    done
done

# 10b. social_untrusted tools passed to _react_scope_tools_for_step still contain ZERO swarm_* tools
untrusted_sc=$(native_tools_resolve_profile "social_untrusted")
untrusted_scoped=$(_react_scope_tools_for_step "$untrusted_sc" "Step 1: Query swarm_peers" 1)
if echo "$untrusted_scoped" | jq -e 'any(.[]; .function.name | startswith("swarm_"))' >/dev/null; then
    echo "SECURITY VIOLATION: swarm_* leaked through scoping for social_untrusted" >&2
    exit 1
fi

# 10c. Comment-only / whitespace-only bash_exec MUST fail fast with exit_code=1 & NOOP_BASH_COMMAND
noop_res=$(execute_native_tool "bash_exec" '{"command": "# I MUST call swarm_peers\n# Final try."}')
echo "$noop_res" | jq -e '.exit_code == 1 and (.content | contains("NOOP_BASH_COMMAND")) and (.content | contains("swarm_peers"))' >/dev/null || {
    echo "NOOP bash guard failed: $noop_res" >&2
    exit 1
}
cls=$(_react_classify_circuit_state "bash_exec" '{"command":"# stop"}' "$(echo "$noop_res" | jq -r '.content')" 0 1 0)
[ "$cls" = "NOOP_BASH_LOOP" ] || { echo "Expected NOOP_BASH_LOOP classification, got '$cls'" >&2; exit 1; }

# 10d. Self-delegation guard returns explicit actionable hint
self_ws=$(execute_native_tool "swarm_web_search" '{"query":"cardano","peer":"Hiram"}')
echo "$self_ws" | jq -e '.exit_code == 1 and (.content | contains("cannot_delegate_to_self")) and (.content | contains("You ARE"))' >/dev/null || {
    echo "Self-delegation guard failed: $self_ws" >&2
    exit 1
}
echo "MASKING_NOOP_SELFGUARD_OK"
BASH
if [ $? -eq 0 ]; then pass "ReAct milestone scoping preserves swarm_*, comment-only bash_exec guard (NOOP_BASH_LOOP) & self-delegation hint"; else fail "ReAct scoping / no-op guard / self-guard"; fi

# ── 11. Discord Multi-Bot Mention Collision Guard ────────────────────────────
python3 - "$LODGE_DIR" <<'PY'
import json, re, subprocess, sys
lodge_dir = sys.argv[1]
src = open(f"{lodge_dir}/lib/comms/discord_bridge.sh", encoding="utf-8").read()
m = re.search(r"pending_mention=\$\(echo \"\$ch_msgs\" \| jq -c.*?'\n(.*?)\n\s*' 2>/dev/null", src, re.DOTALL)
assert m, "Could not extract jq filter from discord_bridge.sh"
jq_prog = m.group(1).replace("'\\''", "'")

def run_filter(msgs, *, bid, callsign, mode="federated"):
    r = subprocess.run(
        [
            "jq", "-c",
            "--arg", "bid", bid,
            "--arg", "lseen", "1000",
            "--arg", "callsign", callsign,
            "--arg", "mode", mode,
            "--arg", "posture", "direct-on-mention",
            "--arg", "master_bid", "",
            "--arg", "peer_bots", ",111,222,",
            "--argjson", "persisted_hops", "0",
            "--argjson", "max_hops", "5",
            jq_prog,
        ],
        input=json.dumps(msgs), text=True, capture_output=True, check=True,
    )
    return r.stdout.strip()

GEORGE_ID, HIRAM_ID = "111", "222"

# Case A: "<@George> Check swarm_peers to compare your speed with Hiram..." -> George YES, Hiram NO!
msg_a = [{"id": "2000", "author": {"id": "999", "username": "dabe", "bot": False}, "content": f"<@{GEORGE_ID}> Check swarm_peers to compare your speed with Hiram, then use swarm_web_search to have Hiram run a quick search."}]
assert run_filter(msg_a, bid=GEORGE_ID, callsign="george") != "", "George MUST trigger on <@GEORGE_ID>"
assert run_filter(msg_a, bid=HIRAM_ID, callsign="hiram") == "", "Hiram MUST NOT hijack <@GEORGE_ID> message mentioning Hiram mid-sentence!"

# Case B: "@George compare your speed with Hiram" -> George YES, Hiram NO!
msg_b = [{"id": "2001", "author": {"id": "999", "username": "dabe", "bot": False}, "content": "@George compare your speed with Hiram"}]
assert run_filter(msg_b, bid=GEORGE_ID, callsign="george") != ""
assert run_filter(msg_b, bid=HIRAM_ID, callsign="hiram") == ""

# Case C: Both explicitly mentioned -> BOTH trigger!
msg_c = [{"id": "2002", "author": {"id": "999", "username": "dabe", "bot": False}, "content": f"<@{GEORGE_ID}> and <@{HIRAM_ID}> check in"}]
assert run_filter(msg_c, bid=GEORGE_ID, callsign="george") != ""
assert run_filter(msg_c, bid=HIRAM_ID, callsign="hiram") != ""

# Case D: Plain mid-sentence "Hey Hiram how are you" (no other mention) -> Hiram YES!
msg_d = [{"id": "2003", "author": {"id": "999", "username": "dabe", "bot": False}, "content": "Hey Hiram how are you doing today?"}]
assert run_filter(msg_d, bid=HIRAM_ID, callsign="hiram") != ""

# Case E: Email address bob@example.com + bare Hiram -> Hiram YES (email @ does not count as mentioning another bot!)
msg_e = [{"id": "2004", "author": {"id": "999", "username": "dabe", "bot": False}, "content": "Hiram send a note to bob@example.com"}]
assert run_filter(msg_e, bid=HIRAM_ID, callsign="hiram") != ""

# Case F: Direct followup after Hiram spoke, when human explicitly pings <@George> -> Hiram NO!
msg_f = [
    {"id": "2006", "author": {"id": "999", "username": "dabe", "bot": False}, "content": f"<@{GEORGE_ID}> your turn now"},
    {"id": "2005", "author": {"id": HIRAM_ID, "username": "Hiram", "bot": True}, "content": "Previous reply from Hiram"},
]
assert run_filter(msg_f, bid=HIRAM_ID, callsign="hiram") == "", "Hiram MUST NOT hijack direct followup addressed to <@GEORGE_ID>"
assert run_filter(msg_f, bid=GEORGE_ID, callsign="george") != ""
print("DISCORD_ROUTING_OK")
PY
if [ $? -eq 0 ]; then pass "Discord multi-bot mention guard (blocks @George...Hiram hijack, preserves plain/dual/email mentions)"; else fail "Discord multi-bot mention guard"; fi

# ── 12. Swarm-Assisted Circuit Breaker / Peer Rescue Failover ────────────────
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"
TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/rescue_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/workspaces/s_rescue" "$GEORGE_DIR/swarm"

# Write a deterministic mock swarm_daemon.py that validates --rescue flag & returns a rescued result
MOCK_DAEMON="$TMP_ROOT/mock_swarm_daemon.py"
cat > "$MOCK_DAEMON" <<'PY'
import json, sys
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "peers-summary":
    print(json.dumps({
        "self_node": "Hiram",
        "recommended_heavy_peer": "george",
        "peers": [{"node_id": "george", "state": "online", "active_tasks_count": 0}],
    }))
    sys.exit(0)
if cmd == "task-delegate":
    assert "--rescue" in sys.argv, f"Expected --rescue flag, got {sys.argv}"
    print(json.dumps({
        "ok": True,
        "task_id": "rescue_mock_1",
        "peer": "george",
        "executor": "george",
        "ring_id": "CDE5B709",
        "elapsed_ms": 412,
        "output": "RESCUED_ANSWER_FROM_GEORGE: Cardano Voltaire DRep governance is live.",
    }))
    sys.exit(0)
sys.exit(1)
PY

source "$LODGE_DIR/lib/core/react.sh"
export REACT_SWARM_DAEMON_PY="$MOCK_DAEMON"
sdir="$GEORGE_DIR/workspaces/s_rescue"
macro="$sdir/macro_memory.json"
msgs="$sdir/messages.json"
hd="$sdir/honeydew.json"
echo '{"status":"IN_PROGRESS"}' > "$macro"
echo '[]' > "$msgs"
echo '{"items":[{"id":1,"task":"Search news","status":"pending"}]}' > "$hd"

# 12a. First-choice failover rescues cleanly, writes final_reply.txt, marks macro SWARM_RESCUED!
_SWARM_RESCUE_ATTEMPTED=0
tool_filter="social+ops"
_react_swarm_rescue_failover "s_rescue" "$TMP_ROOT" "$sdir" "endpoint_empty_response" "Get latest Cardano news" "$msgs" "$macro" "$hd" >/dev/null
grep -q "RESCUED_ANSWER_FROM_GEORGE" "$sdir/final_reply.txt"
[ "$(jq -r '.status' "$macro")" = "SWARM_RESCUED" ]
[ "$(jq -r '.items[0].status' "$hd")" = "done" ]

# 12b. Anti-ping-pong guards: second attempt in same session, SWARM_HOP_TTL=0, SWARM_DELEGATED_BY, social_untrusted MUST fail closed!
if _react_swarm_rescue_failover "s_rescue" "$TMP_ROOT" "$sdir" "repeat" "goal" "$msgs" "$macro" "$hd" >/dev/null 2>&1; then
    echo "FAIL: second rescue attempt in same session should be blocked" >&2; exit 1
fi
_SWARM_RESCUE_ATTEMPTED=0
if SWARM_HOP_TTL=0 _react_swarm_rescue_failover "s_rescue" "$TMP_ROOT" "$sdir" "loop" "goal" "$msgs" "$macro" "$hd" >/dev/null 2>&1; then
    echo "FAIL: SWARM_HOP_TTL=0 must block rescue" >&2; exit 1
fi
if SWARM_DELEGATED_BY=george _react_swarm_rescue_failover "s_rescue" "$TMP_ROOT" "$sdir" "loop" "goal" "$msgs" "$macro" "$hd" >/dev/null 2>&1; then
    echo "FAIL: SWARM_DELEGATED_BY must block rescue" >&2; exit 1
fi
if tool_filter=social_untrusted _react_swarm_rescue_failover "s_rescue" "$TMP_ROOT" "$sdir" "loop" "goal" "$msgs" "$macro" "$hd" >/dev/null 2>&1; then
    echo "FAIL: social_untrusted must never bypass policy via swarm rescue" >&2; exit 1
fi
echo "SWARM_RESCUE_FAILOVER_OK"
BASH
if [ $? -eq 0 ]; then pass "Swarm-assisted circuit breaker failover (peer rescue, final_reply.txt, anti-ping-pong & policy guards)"; else fail "Swarm-assisted circuit breaker failover"; fi

# ── 13. Policy-Gated Zero-Touch Fleet code_sync (Dirty Guard, FF-Only, Cache Clear, Reply-Before-Restart) ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, subprocess, sys, time
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
bare = os.path.join(tmp_root, "remote.git")
seed = os.path.join(tmp_root, "seed_repo")
node_repo = os.path.join(tmp_root, "node_repo")
gdir = os.path.join(tmp_root, "code_sync_gdir")
os.makedirs(os.path.join(gdir, "cache"), exist_ok=True)

def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()

subprocess.run(["git", "init", "--bare", bare], check=True, capture_output=True)
subprocess.run(["git", "clone", bare, seed], check=True, capture_output=True)
git(seed, "config", "user.name", "Test")
git(seed, "config", "user.email", "test@example.com")
git(seed, "checkout", "-b", "develop")
Path(seed, "app.txt").write_text("v1\n", encoding="utf-8")
git(seed, "add", "app.txt")
git(seed, "commit", "-m", "v1")
git(seed, "push", "-u", "origin", "develop")

subprocess.run(["git", "clone", "-b", "develop", bare, node_repo], check=True, capture_output=True)
old_sha = git(node_repo, "rev-parse", "--short", "HEAD")

# Push v2 to bare remote
Path(seed, "app.txt").write_text("v2\n", encoding="utf-8")
git(seed, "add", "app.txt")
git(seed, "commit", "-m", "v2")
git(seed, "push", "origin", "develop")
expected_new_sha = git(seed, "rev-parse", "--short", "HEAD")
assert old_sha != expected_new_sha

os.environ["LODGE_DIR"] = node_repo
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "Hiram"
os.environ["SWARM_TEST_NO_RESTART"] = "1"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp
import swarm_daemon as sd

orig_lodge = sd.LODGE_DIR
sd.LODGE_DIR = Path(node_repo)
sp.host_swarm("hiram-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="C6D3C88F")
psk = sp.get_ring_psk("C6D3C88F")
topic = "bl/C6D3C88F/task/req/Hiram"
addr = sp.format_addr("C6D3C88F", sp.derive_node_id_hex("george"))
qos_ok = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)

events = []
orig_pub = sd.mqtt_publish_signed
orig_sched = sd._schedule_detached_daemon_restart
def _fake_pub(pub_topic, payload_obj, **kwargs):
    events.append(("reply", pub_topic, dict(payload_obj)))
    return True, payload_obj
def _fake_sched(delay_sec=2.0):
    events.append(("restart_scheduled", delay_sec))
    return True

sd.mqtt_publish_signed = _fake_pub
sd._schedule_detached_daemon_restart = _fake_sched
try:
    # 13a. Policy gate: ops_only MUST be denied for code_sync (requires full_trust!)
    sp.set_peer_tool_trust("ops_only")
    f_deny = sp.sign_frame(
        {"type": "task_req", "task_id": "sync_deny_1", "kind": "code_sync", "remote": "origin", "branch": "develop"},
        psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos_ok,
    )
    sd.handle_inbound_message(topic, json.dumps(f_deny), cluster_id="hiram-lodge", self_node="Hiram")
    for _ in range(40):
        if len(events) >= 1: break
        time.sleep(0.05)
    assert events[0][0] == "reply" and events[0][2]["ok"] is False and "code_sync_requires_full_trust" in events[0][2]["error"]

    # 13b. Dirty tracked file guard: refuses to clobber WIP!
    sp.set_peer_tool_trust("full_trust")
    Path(node_repo, "app.txt").write_text("dirty wip\n", encoding="utf-8")
    f_dirty = sp.sign_frame(
        {"type": "task_req", "task_id": "sync_dirty_2", "kind": "code_sync", "remote": "origin", "branch": "develop"},
        psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos_ok,
    )
    sd.handle_inbound_message(topic, json.dumps(f_dirty), cluster_id="hiram-lodge", self_node="Hiram")
    for _ in range(40):
        if len(events) >= 2: break
        time.sleep(0.05)
    assert events[1][0] == "reply" and events[1][2]["ok"] is False and events[1][2]["error"] == "dirty_working_tree"
    # Restore tracked file; leave an untracked scratch file (must NOT block sync!)
    git(node_repo, "checkout", "--", "app.txt")
    Path(node_repo, "untracked_note.txt").write_text("ok\n", encoding="utf-8")
    cache_f = Path(gdir, "cache", "merged_tools.json")
    cache_f.write_text("[]", encoding="utf-8")

    # 13c. Clean FF-only sync succeeds, clears merged_tools.json, replies FIRST, schedules restart SECOND!
    f_ok = sp.sign_frame(
        {"type": "task_req", "task_id": "sync_ok_3", "kind": "code_sync", "remote": "origin", "branch": "develop", "restart_daemon": True},
        psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos_ok,
    )
    sd.handle_inbound_message(topic, json.dumps(f_ok), cluster_id="hiram-lodge", self_node="Hiram")
    for _ in range(60):
        if len(events) >= 4: break
        time.sleep(0.05)
    assert events[2][0] == "reply", f"Expected reply before restart, got {events}"
    body = events[2][2]
    assert body["ok"] is True and body["old_sha"] == old_sha and body["new_sha"] == expected_new_sha
    assert body["updated"] is True and body["cache_cleared"] is True and body["restarting"] is True
    assert not cache_f.exists(), "merged_tools.json must be deleted on code_sync"
    assert events[3] == ("restart_scheduled", 2.0), f"Expected detached restart scheduled AFTER reply, got {events}"
finally:
    sd.mqtt_publish_signed = orig_pub
    sd._schedule_detached_daemon_restart = orig_sched
    sd.LODGE_DIR = orig_lodge
print("CODE_SYNC_OK")
PY
if [ $? -eq 0 ]; then pass "Policy-gated code_sync (full_trust gate, dirty WIP refusal, FF-only update, cache clear, reply-before-restart)"; else fail "Policy-gated code_sync"; fi

# Verify swarm_sync_peer tool isolation (present in trusted profiles, strictly absent in social_untrusted)
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/sync_tool_iso"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/cache"
source "$LODGE_DIR/lib/tools/native_tools.sh"
source "$LODGE_DIR/lib/core/react.sh"
sc=$(native_tools_resolve_profile "social+ops")
echo "$sc" | jq -e 'any(.[]; .function.name == "swarm_sync_peer")' >/dev/null
scoped=$(_react_scope_tools_for_step "$sc" "Step 1: Query swarm_peers and sync fleet" 1)
echo "$scoped" | jq -e 'any(.[]; .function.name == "swarm_sync_peer")' >/dev/null
untrusted=$(native_tools_resolve_profile "social_untrusted")
if echo "$untrusted" | jq -e 'any(.[]; .function.name == "swarm_sync_peer")' >/dev/null; then
    echo "SECURITY VIOLATION: swarm_sync_peer leaked into social_untrusted!" >&2; exit 1
fi
BASH
if [ $? -eq 0 ]; then pass "swarm_sync_peer schema mounted in trusted profiles, preserved in ReAct scoping & isolated from social_untrusted"; else fail "swarm_sync_peer isolation"; fi

# ── 14. Read-Only Deploy Key Generator & GitHub HTTPS Token URL Guard ────────
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "deploy_key_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "Hiram"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_daemon as sd

# 14a. GitHub URL conversion (strictly github.com only — never leaks tokens to non-GitHub hosts!)
assert sd._github_https_url_from_remote("git@github.com:dabe-19/blue-lodge.git") == "https://github.com/dabe-19/blue-lodge.git"
assert sd._github_https_url_from_remote("ssh://git@github.com/dabe-19/blue-lodge") == "https://github.com/dabe-19/blue-lodge.git"
assert sd._github_https_url_from_remote("https://github.com/dabe-19/blue-lodge.git") == "https://github.com/dabe-19/blue-lodge.git"
assert sd._github_https_url_from_remote("https://evil.example.com/dabe-19/blue-lodge.git") == ""
assert sd._github_https_url_from_remote("git@gitlab.com:dabe-19/blue-lodge.git") == ""

# 14b. init_deploy_key creates 0600 ed25519 keypair and is idempotent
res1 = sd.init_deploy_key()
assert res1["ok"] and res1["status"] == "created" and res1["public_key"].startswith("ssh-ed25519 ")
assert oct(os.stat(res1["key_path"]).st_mode & 0o777) == "0o600"
res2 = sd.init_deploy_key()
assert res2["ok"] and res2["status"] == "existing" and res2["public_key"] == res1["public_key"]
print("DEPLOY_KEY_AND_URL_GUARD_OK")
PY
if [ $? -eq 0 ]; then pass "Read-only deploy_key generator (0600 ed25519, idempotent) & strict github.com PAT URL guard"; else fail "Deploy key & URL guard"; fi

# ── 15. Phase A Async Promises, Persistent task/result Listener & Orphan Wake ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "async_promise_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_protocol as sp
import swarm_daemon as sd

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
psk = sp.get_ring_psk("CDE5B709")

# 15a. _build_topics_for_rings includes persistent task/result/george/#
rings = sd.collect_active_rings()
topics = sd._build_topics_for_rings(rings, "george")
assert "bl/CDE5B709/task/result/george/#" in topics, f"Missing persistent result topic: {topics}"

# 15b. Active caller session receives live injection in .swarm_results_inbox.jsonl
active_ws = Path(tmp_root, "ws_active_session")
active_ws.mkdir(parents=True, exist_ok=True)
sd.register_pending_task(
    task_id="task_async_live_1",
    kind="react_task",
    peer="Hiram",
    ring_id="CDE5B709",
    caller_session_dir=str(active_ws),
    objective="Analyze McCabe wind shift",
    timeout_sec=600,
)
st_running = sd.get_task_status("task_async_live_1")
assert st_running["ok"] and st_running["status"] == "running"

res_topic = "bl/CDE5B709/task/result/george/task_async_live_1"
addr = sp.format_addr("CDE5B709", sp.derive_node_id_hex("Hiram"))
qos = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)
f_res = sp.sign_frame(
    {
        "type": "task_result",
        "task_id": "task_async_live_1",
        "kind": "react_task",
        "ok": True,
        "executor": "Hiram",
        "elapsed_ms": 4200,
        "summary": "Wind shifting NW 12mph",
        "output": "Detailed McCabe wind shift report from Hiram.",
    },
    psk=psk, sender="Hiram", topic=res_topic, ring_id="CDE5B709", addr=addr, qos_tag=qos,
)
handled = sd.handle_inbound_message(res_topic, json.dumps(f_res), cluster_id="blue-lodge", self_node="george")
assert handled["handled"] and handled["ok"] and handled["delivery"] == "injected_active_session", f"Unexpected: {handled}"

# Verify task_results/<id>.json + pending_tasks.json + .swarm_results_inbox.jsonl + await_task_result
st_done = sd.get_task_status("task_async_live_1")
assert st_done["status"] == "completed" and "Detailed McCabe" in st_done["result"]["output"]
aw = sd.await_task_result("task_async_live_1", timeout_sec=5)
assert aw["ok"] is True and aw["executor"] == "Hiram"
inbox_lines = (active_ws / ".swarm_results_inbox.jsonl").read_text(encoding="utf-8").strip().splitlines()
assert len(inbox_lines) == 1 and json.loads(inbox_lines[0])["task_id"] == "task_async_live_1"

# 15c. Finished caller session (.done exists) triggers orphan wake fallback into orphan_results.jsonl & agent_inbox.jsonl
done_ws = Path(tmp_root, "ws_done_session")
done_ws.mkdir(parents=True, exist_ok=True)
(done_ws / ".done").touch()
sd.register_pending_task(
    task_id="task_async_orphan_2",
    kind="react_task",
    peer="Hiram",
    ring_id="CDE5B709",
    caller_session_dir=str(done_ws),
    objective="Orphaned deep research",
    timeout_sec=600,
)
res_topic2 = "bl/CDE5B709/task/result/george/task_async_orphan_2"
f_res2 = sp.sign_frame(
    {
        "type": "task_result",
        "task_id": "task_async_orphan_2",
        "kind": "react_task",
        "ok": True,
        "executor": "Hiram",
        "elapsed_ms": 8100,
        "summary": "Orphan completed",
        "output": "Finished after caller exited.",
    },
    psk=psk, sender="Hiram", topic=res_topic2, ring_id="CDE5B709", addr=addr, qos_tag=qos,
)
h2 = sd.handle_inbound_message(res_topic2, json.dumps(f_res2), cluster_id="blue-lodge", self_node="george")
assert h2["handled"] and h2["delivery"] == "orphan_dialogue_wake", f"Expected orphan wake, got {h2}"
assert not (done_ws / ".swarm_results_inbox.jsonl").exists()
orph_lines = (Path(gdir) / "swarm" / "orphan_results.jsonl").read_text(encoding="utf-8").strip().splitlines()
assert any(json.loads(x)["task_id"] == "task_async_orphan_2" for x in orph_lines)
inb = sd.read_inbox(limit=10)
assert any(m.get("task_id") == "task_async_orphan_2" and m.get("urgency") == "wake" and m.get("intent") == "handoff" for m in inb)
print("ASYNC_PROMISE_AND_ORPHAN_WAKE_OK")
PY
if [ $? -eq 0 ]; then pass "Phase A async promises (persistent task/result/# listener, active session inbox injection, orphan wake fallback, status & await)"; else fail "Phase A async promises"; fi

# ── 16. Phase A Bash Tools (swarm_task_status/await), Atomic Drain & Inherited Lease Guard ─
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/async_promise_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/cache"

source "$LODGE_DIR/lib/tools/native_tools.sh"
source "$LODGE_DIR/lib/core/react.sh"
source "$LODGE_DIR/lib/ipc/fifo_ipc.sh"

# 16a. Schemas mounted in trusted profiles, preserved in ReAct scoping, excluded from social_untrusted
sc=$(native_tools_resolve_profile "social+ops")
for tname in swarm_task_status swarm_task_await; do
    echo "$sc" | jq -e --arg n "$tname" 'any(.[]; .function.name == $n)' >/dev/null
done
scoped=$(_react_scope_tools_for_step "$sc" "Step 1: Check swarm task status and await result" 1)
for tname in swarm_task_status swarm_task_await; do
    echo "$scoped" | jq -e --arg n "$tname" 'any(.[]; .function.name == $n)' >/dev/null
done
untrusted=$(native_tools_resolve_profile "social_untrusted")
for tname in swarm_task_status swarm_task_await; do
    if echo "$untrusted" | jq -e --arg n "$tname" 'any(.[]; .function.name == $n)' >/dev/null; then
        echo "SECURITY VIOLATION: $tname leaked into social_untrusted!" >&2; exit 1
    fi
done

# 16b. Live Bash dispatch of swarm_task_status & swarm_task_await against recorded result
st_res=$(execute_native_tool "swarm_task_status" '{"task_id":"task_async_live_1"}')
echo "$st_res" | jq -e '.exit_code == 0 and (.content | contains("Detailed McCabe"))' >/dev/null
aw_res=$(execute_native_tool "swarm_task_await" '{"task_id":"task_async_live_1","timeout_sec":5}')
echo "$aw_res" | jq -e '.exit_code == 0 and (.content | contains("COMPLETED by Hiram"))' >/dev/null

# 16c. Atomic _react_drain_swarm_results_inbox drains .swarm_results_inbox.jsonl into messages.json & scratchpad.md
active_ws="$TMP_ROOT/ws_active_session"
echo '[{"role":"system","content":"sys"}]' > "$active_ws/messages.json"
: > "$active_ws/scratchpad.md"
_react_drain_swarm_results_inbox "$active_ws" "$active_ws/messages.json" >/dev/null
[ ! -f "$active_ws/.swarm_results_inbox.jsonl" ]
jq -e 'length == 2 and (.[1].content | contains("SWARM ASYNC RESULT ARRIVED")) and (.[1].content | contains("Detailed McCabe"))' "$active_ws/messages.json" >/dev/null
grep -q "Detailed McCabe" "$active_ws/scratchpad.md"

# 16d. Inherited SWARM_LEASE_HELD_ENDPOINT skips re-acquiring/releasing parent lease (prevents 1-slot deadlock)
ACTIVE_ENDPOINT_ID="cuda-dual-rtx3060-frontier" \
SWARM_LEASE_HELD_ENDPOINT="cuda-dual-rtx3060-frontier" \
SWARM_LEASE_HELD_ID="lease_parent_99" \
SWARM_LEASE_HELD_EPOCH="7" \
bash -c '
    source "'"$LODGE_DIR"'/lib/ipc/fifo_ipc.sh"
    ipc_acquire_inference_lease 50 "child_task" 5
    [ "$ACTIVE_LEASE_ID" = "lease_parent_99" ] && [ "$ACTIVE_LEASE_EPOCH" = "7" ]
    ipc_release_inference_lease "child_task"
'
echo "PHASE_A_BASH_AND_LEASE_OK"
BASH
if [ $? -eq 0 ]; then pass "Phase A Bash tools (swarm_task_status/await), atomic inbox drain & inherited parent lease guard"; else fail "Phase A Bash tools & drain"; fi

# ── 17. Phase B Autonomous Dialogue Engine (Config, Envelope, Guards, Budget, Novelty) ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "dialogue_b_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_protocol as sp
import swarm_daemon as sd
import swarm_dialogue as dl

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
psk = sp.get_ring_psk("CDE5B709")

# 17a. Unified tunable config, validation clamping & env overrides
cfg0 = dl.load_dialogue_config()
assert cfg0["dialogue_mode"] == "active" and cfg0["wake_debounce_sec"] == 30 and cfg0["max_thread_messages"] == 10
cfg1 = dl.update_dialogue_config({"wake_debounce_sec": 3, "daily_turn_budget": 999, "disabled_tools": ["bash_exec", "+crypto", "BAD;INJECT"]})
assert cfg1["wake_debounce_sec"] == 5, "Should clamp low debounce to 5s"
assert cfg1["daily_turn_budget"] == 200, "Should clamp high budget to 200"
assert cfg1["disabled_tools"] == ["bash_exec", "+crypto"], f"Unexpected disabled_tools: {cfg1['disabled_tools']}"
os.environ["SWARM_DIALOGUE_MODE"] = "batch_only"
try:
    assert dl.load_dialogue_config()["dialogue_mode"] == "batch_only"
finally:
    os.environ.pop("SWARM_DIALOGUE_MODE", None)
dl.reset_dialogue_config()

# 17b. Constructive templates & canonical `urgency` + protocol gavel on terminal intents
tpl_doc = dl.load_templates()
assert len(tpl_doc.get("templates") or {}) == 7
p_deb = dl.build_dialogue_payload(message="Should we raise novelty cutoff to 0.78?", to="Hiram", template="hypothesis_debate")
assert p_deb["intent"] == "debate" and p_deb["urgency"] == "wake" and p_deb["expects_reply"] is True and p_deb["max_thread_messages"] == 10
assert "wake_mode" not in p_deb, "Must use canonical field name `urgency`, never `wake_mode`"
p_cls = dl.build_dialogue_payload(message="Closing thread.", to="Hiram", intent="closure", urgency="wake", expects_reply=True)
assert p_cls["expects_reply"] is False and p_cls["urgency"] == "passive", "Protocol gavel must force closure expects_reply=False"

# 17c. should_wake_for_inbound: direct wake, passive/off, terminal, max_messages, 3+ node broadcast anti-storm
meta_open = {"status": "open", "max_thread_messages": 4, "ring_id": "CDE5B709"}
ok_w, r_w = dl.should_wake_for_inbound(
    {"sender": "Hiram", "channel": "direct", "intent": "question", "urgency": "wake", "expects_reply": True, "turn_index": 1, "max_thread_messages": 4, "message": "Check commit:61c70aa"},
    meta_open, self_node="george",
)
assert ok_w and r_w == "eligible_wake"

# Non-master unaddressed broadcast MUST NOT wake (prevents 3+ node reply storm)
ok_bc_sub, r_bc_sub = dl.should_wake_for_inbound(
    {"sender": "george", "channel": "broadcast", "ring_id": "AAAAAAAA", "intent": "question", "urgency": "wake", "expects_reply": True, "turn_index": 1, "max_thread_messages": 4, "message": "Anyone checked logs?"},
    {"status": "open", "ring_id": "AAAAAAAA"}, self_node="Hiram",
)
assert not ok_bc_sub and r_bc_sub == "broadcast_not_addressed_and_not_master"
# Addressed broadcast MUST wake
ok_bc_addr, r_bc_addr = dl.should_wake_for_inbound(
    {"sender": "george", "channel": "broadcast", "ring_id": "AAAAAAAA", "intent": "question", "urgency": "wake", "expects_reply": True, "turn_index": 1, "max_thread_messages": 4, "message": "@Hiram can you check logs?"},
    {"status": "open", "ring_id": "AAAAAAAA"}, self_node="Hiram",
)
assert ok_bc_addr and r_bc_addr == "eligible_wake"

# 17d. Budget & per-peer wake cooldown
dl.update_dialogue_config({"daily_turn_budget": 2, "wake_cooldown_sec": 60})
ok1, _, _ = dl.check_and_consume_budget(peer="Hiram", dry_run=False, now=10000)
assert ok1
ok2, r2, _ = dl.check_and_consume_budget(peer="Hiram", dry_run=False, now=10010)
assert not ok2 and r2.startswith("peer_cooldown_")
ok3, _, _ = dl.check_and_consume_budget(peer="Hiram", dry_run=False, now=10070)
assert ok3
ok4, r4, _ = dl.check_and_consume_budget(peer="node3", dry_run=False, now=10075)
assert not ok4 and r4 == "daily_budget_exhausted"
dl.reset_dialogue_config()

# 17e. End-to-end handle_inbound_message + process_thread_reply + 3-gram novelty auto-downgrade to closure
topic = "bl/CDE5B709/agent/direct/george"
addr = sp.format_addr("CDE5B709", sp.derive_node_id_hex("Hiram"))
qos = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)
orig_text = "Checked lib/core/react.sh and confirmed commit:61c70aa drains swarm_results_inbox atomically on every turn without touching pending_steer."
in_payload = dl.build_dialogue_payload(
    message=orig_text, to="george", agent="Hiram", thread_id="dlg_novelty_1",
    turn_index=1, max_thread_messages=6, intent="peer_review", urgency="wake",
    topic_tag="react_review", context_refs=["commit:61c70aa"],
)
f_in = sp.sign_frame(in_payload, psk=psk, sender="Hiram", topic=topic, ring_id="CDE5B709", addr=addr, qos_tag=qos)
h = sd.handle_inbound_message(topic, json.dumps(f_in), cluster_id="blue-lodge", self_node="george")
assert h["handled"] and h["thread_id"] == "dlg_novelty_1"

published = []
def _mock_runner(**kwargs):
    # Echo nearly identical phrasing with [DIALOGUE_ACTION: reply] -> novelty guard MUST auto-downgrade to closure!
    return True, orig_text + " Agreed.\n[DIALOGUE_ACTION: reply]", "", ""
def _mock_pub(*, peer, ring_id, payload):
    published.append(payload)
    return True, {**payload, "sender": "george", "seq": 99}

journals = []
discords = []
res = dl.process_thread_reply(
    "dlg_novelty_1",
    runner_fn=_mock_runner,
    publish_fn=_mock_pub,
    journal_writer=lambda txt: (journals.append(txt) or True, ""),
    discord_poster=lambda txt: (discords.append(txt) or True, ""),
    force=True,
)
assert res["ok"] is True and res["novelty_downgraded"] is True and res["intent"] == "closure" and res["expects_reply"] is False
assert len(published) == 1 and published[0]["intent"] == "closure" and published[0]["turn_index"] == 2
assert len(journals) == 1 and "dlg_novelty_1" in journals[0]
assert len(discords) == 1 and "Swarm Dialogue Closed" in discords[0]
print("PHASE_B_DIALOGUE_ENGINE_OK")
PY
if [ $? -eq 0 ]; then pass "Phase B dialogue engine (tunable config, 7 templates, canonical urgency, broadcast anti-storm, budget/cooldown, novelty closure)"; else fail "Phase B dialogue engine"; fi

# ── 18. Phase C Consolidation, Grounding Filter, Approval Gate, Check-In & Tool Deny-List ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "dialogue_c_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_protocol as sp
import swarm_dialogue as dl

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")

# 18a. Ungrounded banter thread -> journal ONLY (never promoted to .george/memories/)
dl.record_dialogue_turn(
    direction="outbound",
    frame={"sender": "george", "to": "Hiram", "thread_id": "dlg_banter_1", "turn_index": 1, "max_thread_messages": 2, "intent": "question", "urgency": "batch", "message": "Hey brother, how is the weather?"},
    ring_id="CDE5B709", channel="direct",
)
dl.record_dialogue_turn(
    direction="inbound",
    frame={"sender": "Hiram", "to": "george", "thread_id": "dlg_banter_1", "turn_index": 2, "max_thread_messages": 2, "intent": "closure", "urgency": "passive", "message": "Doing great, sunny skies!"},
    ring_id="CDE5B709", channel="direct",
)
j_log, d_log = [], []
c_banter = dl.consolidate_closed_thread(
    "dlg_banter_1",
    journal_writer=lambda t: (j_log.append(t) or True, ""),
    discord_poster=lambda t: (d_log.append(t) or True, ""),
)
assert c_banter["ok"] and c_banter["grounded"] is False and c_banter["memory_promoted"] is False and c_banter["journal_written"] is True
assert len(d_log) == 1, "Master (#1) node should still send Discord summary on multi-turn close"

# 18b. Grounded thread with require_memory_approval=False -> auto-promotes to .george/memories/swarm_*.md
dl.update_dialogue_config({"require_memory_approval": False})
dl.record_dialogue_turn(
    direction="outbound",
    frame={"sender": "george", "to": "Hiram", "thread_id": "dlg_grounded_auto", "turn_index": 1, "max_thread_messages": 2, "intent": "peer_review", "urgency": "wake", "context_refs": ["lib/core/react.sh"], "message": "Reviewed lib/core/react.sh around commit:61c70aa."},
    ring_id="CDE5B709", channel="direct",
)
dl.record_dialogue_turn(
    direction="inbound",
    frame={"sender": "Hiram", "to": "george", "thread_id": "dlg_grounded_auto", "turn_index": 2, "max_thread_messages": 2, "intent": "closure", "urgency": "passive", "message": "Confirmed PASS=17 in tests/test_swarm_dual_ring_mtls.sh."},
    ring_id="CDE5B709", channel="direct",
)
c_auto = dl.consolidate_closed_thread(
    "dlg_grounded_auto",
    journal_writer=lambda t: (True, ""),
    discord_poster=lambda t: (True, ""),
)
assert c_auto["ok"] and c_auto["grounded"] is True and c_auto["memory_promoted"] is True
assert Path(c_auto["memory_path"]).is_file() and "/memories/swarm_" in c_auto["memory_path"]

# 18c. Grounded thread with require_memory_approval=True -> stages in pending_memory/ until 1-click approve
dl.update_dialogue_config({"require_memory_approval": True})
dl.record_dialogue_turn(
    direction="outbound",
    frame={"sender": "george", "to": "Hiram", "thread_id": "dlg_grounded_gate", "turn_index": 1, "max_thread_messages": 2, "intent": "debate", "urgency": "wake", "context_refs": ["commit:eb0c004"], "message": "Check commit:eb0c004 spec."},
    ring_id="CDE5B709", channel="direct",
)
dl.record_dialogue_turn(
    direction="inbound",
    frame={"sender": "Hiram", "to": "george", "thread_id": "dlg_grounded_gate", "turn_index": 2, "max_thread_messages": 2, "intent": "closure", "urgency": "passive", "message": "Verified docs/SWARM_AUTONOMOUS_DIALOGUE_PLAN.md."},
    ring_id="CDE5B709", channel="direct",
)
c_gate = dl.consolidate_closed_thread(
    "dlg_grounded_gate",
    journal_writer=lambda t: (True, ""),
    discord_poster=lambda t: (True, ""),
)
assert c_gate["ok"] and c_gate["grounded"] is True and c_gate["memory_promoted"] is False and c_gate["memory_pending_approval"] is True
assert Path(c_gate["memory_path"]).is_file() and "/pending_memory/dlg_grounded_gate.md" in c_gate["memory_path"]

app = dl.approve_pending_memory("dlg_grounded_gate")
assert app["ok"] and Path(app["memory_path"]).is_file() and "/memories/swarm_" in app["memory_path"]
assert not Path(c_gate["memory_path"]).exists(), "Pending file must be removed after promotion"

# 18d. Skip-if-nothing-new check-in gate
fp = dl._local_checkin_fingerprint()
sp._atomic_write_json(dl._last_checkin_path(), {**fp, "last_checkin_at": 1})
ck = dl.maybe_run_periodic_checkin()
assert ck["ok"] and ck.get("skipped") is True and ck.get("reason") == "nothing_new_since_last_checkin"

# 18e. Anchor-kind ranking (SP-E2D407): a single web URL alone is too weak to ground a
# thread; >=2 distinct URLs are grounded but flagged 'grounded_weak_url_only' so Phase C
# journals the digest yet SKIPS memory promotion; any strong anchor (commit/file/scene/
# verified) fully grounds the thread and promotes memory as before.
g1 = dl.evaluate_thread_grounding([{"sender": "Hiram", "message": "floating objects per https://hackernoon.com/18-reports-of-jellyfish-shaped-objects-floating-in-the-sky"}])
assert g1[0] is False and g1[2] == "ungrounded_only_weak_url_anchor", f"single URL must NOT ground: {g1[2]}"

g2 = dl.evaluate_thread_grounding([{"sender": "Hiram", "message": "cross-ref https://a.example/one and https://b.example/two"}])
assert g2[0] is True and g2[2] == "grounded_weak_url_only", f"two distinct URLs must be weak-grounded: {g2[2]}"

g3 = dl.evaluate_thread_grounding([{"sender": "george", "message": "see https://c.example/three and commit:eb0c004"}])
assert g3[0] is True and g3[2] == "grounded_with_2_anchors", f"commit anchor must be strong: {g3[2]}"

# Weak URL-only consolidation: journal digest closes the thread, memory promotion is skipped.
dl.update_dialogue_config({"require_memory_approval": False})
dl.record_dialogue_turn(
    direction="inbound",
    frame={"sender": "Hiram", "to": "george", "thread_id": "dlg_url_only", "turn_index": 1, "max_thread_messages": 2, "intent": "closure", "urgency": "passive", "message": "Found https://a.example/report-one and https://b.example/report-two, nothing local."},
    ring_id="CDE5B709", channel="direct",
)
c_weak = dl.consolidate_closed_thread(
    "dlg_url_only",
    journal_writer=lambda t: (True, ""),
    discord_poster=lambda t: (True, ""),
)
assert c_weak["ok"] and c_weak["grounded"] is True and c_weak["memory_promoted"] is False and c_weak["journal_written"] is True, \
    f"URL-only thread must journal but never promote: {c_weak}"
print("PHASE_C_CONSOLIDATION_AND_CHECKIN_OK")
PY
if [ $? -eq 0 ]; then pass "Phase C consolidation (grounding filter, auto-promote vs approval gate, Master Discord summary, skip-if-nothing-new check-in)"; else fail "Phase C consolidation"; fi

# ── 19. Phase B+C Bash Tool Deny-List (SWARM_DIALOGUE_DISABLED_TOOLS) & Enhanced swarm_message ─
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/dialogue_c_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/cache"

source "$LODGE_DIR/lib/tools/native_tools.sh"

# 19a. SWARM_DIALOGUE_DISABLED_TOOLS strips individual tools AND +bundle tags cleanly
sc_full=$(native_tools_resolve_profile "social+ops+crypto")
echo "$sc_full" | jq -e 'any(.[]; .function.name == "bash_exec")' >/dev/null
echo "$sc_full" | jq -e 'any(.[]; .function.name == "crypto_plan")' >/dev/null

sc_denied=$(SWARM_DIALOGUE_DISABLED_TOOLS="bash_exec,+crypto" native_tools_resolve_profile "social+ops+crypto")
if echo "$sc_denied" | jq -e 'any(.[]; .function.name == "bash_exec" or .function.name == "crypto_plan" or .function.name == "wallet_status")' >/dev/null; then
    echo "FAIL: SWARM_DIALOGUE_DISABLED_TOOLS failed to strip bash_exec/+crypto!" >&2; exit 1
fi
echo "$sc_denied" | jq -e 'any(.[]; .function.name == "file_read")' >/dev/null

# 19b. Enhanced swarm_message schema exposes structured dialogue fields + threads action, pins message as required for llama.cpp GBNF, and stays excluded from social_untrusted
echo "$sc_full" | jq -e 'any(.[]; .function.name == "swarm_message" and (.function.parameters.required | index("action")) != null and (.function.parameters.required | index("message")) != null and ((.function.parameters.properties | keys_unsorted | index("message")) <= 1) and (.function.parameters.properties.urgency.enum | index("wake")) != null and (.function.parameters.properties.action.enum | index("threads")) != null)' >/dev/null
untrusted=$(native_tools_resolve_profile "social_untrusted")
if echo "$untrusted" | jq -e 'any(.[]; .function.name == "swarm_message")' >/dev/null; then
    echo "SECURITY VIOLATION: swarm_message leaked into social_untrusted!" >&2; exit 1
fi

# 19c. Live Bash dispatch of swarm_message action=threads lists our Phase C threads
th_res=$(execute_native_tool "swarm_message" '{"action":"threads","limit":5}')
echo "$th_res" | jq -e '.exit_code == 0 and (.content | contains("dlg_grounded_gate"))' >/dev/null
echo "PHASE_BC_BASH_TOOLS_OK"
BASH
if [ $? -eq 0 ]; then pass "Phase B+C Bash tools (SWARM_DIALOGUE_DISABLED_TOOLS +bundle stripping, enhanced swarm_message schema & isolation)"; else fail "Phase B+C Bash tools"; fi

# ── 20. Phase D CLI/REPL `/swarm dialogue` Controls & Frontend JS Syntax ──────
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/dialogue_c_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
source "$LODGE_DIR/commands/swarm.sh"

# 20a. `/swarm dialogue config set` updates config & `/swarm dialogue config reset` restores defaults
out_set=$(_cmd_swarm "dialogue config set dialogue_mode=batch_only wake_debounce_sec=40")
echo "$out_set" | jq -e '.ok == true and .config.dialogue_mode == "batch_only" and .config.wake_debounce_sec == 40' >/dev/null
out_rst=$(_cmd_swarm "dialogue config reset")
echo "$out_rst" | jq -e '.ok == true and .config.dialogue_mode == "active" and .config.wake_debounce_sec == 30' >/dev/null

# 20b. `/swarm dialogue threads` & `/swarm dialogue show <tid>` work end-to-end
out_thr=$(_cmd_swarm "dialogue threads 10")
echo "$out_thr" | jq -e '.ok == true and (.count >= 2)' >/dev/null
out_show=$(_cmd_swarm "dialogue show dlg_grounded_gate")
echo "$out_show" | jq -e '.ok == true and .thread_id == "dlg_grounded_gate" and (.turn_count == 2)' >/dev/null

# 20c. Syntax check fabric.js (when node is installed)
if command -v node >/dev/null 2>&1; then
    node --check "$LODGE_DIR/web/static/js/fabric.js"
fi
echo "PHASE_D_CLI_AND_UI_SYNTAX_OK"
BASH
if [ $? -eq 0 ]; then pass "Phase D CLI/REPL (/swarm dialogue config/threads/show/reset) & fabric.js syntax check"; else fail "Phase D CLI/REPL & fabric.js syntax"; fi

# ── 21. Non-Blocking Post-Merge Swarm Auto-Sync Hook (Branch/Opt-Out/Rebuild Guards) ─
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/auto_sync_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/swarm"

MOCK_SYNC="$TMP_ROOT/mock_auto_sync_daemon.py"
cat > "$MOCK_SYNC" <<'PY'
import json, sys
print(json.dumps({
    "ok": True, "target": "all", "synced_count": 1, "failed_count": 0,
    "results": [{"ok": True, "peer": "Hiram", "executor": "Hiram", "web_rebuild_recommended": True}],
    "argv": sys.argv[1:],
}))
PY

source "$LODGE_DIR/lib/agents/swarm.sh"
export SWARM_AUTO_SYNC_DAEMON_PY="$MOCK_SYNC"
export SWARM_AUTO_SYNC_SKIP_GIT_PUSH=1

# 21a. Skips feature branches, solo role, and SWARM_AUTO_SYNC_ON_MERGE=0
echo '{"role":"solo"}' > "$GEORGE_DIR/swarm/state.json"
swarm_auto_sync_fleet_async "develop" "solo_test"
echo '{"role":"coordinator"}' > "$GEORGE_DIR/swarm/state.json"
swarm_auto_sync_fleet_async "feature/foo" "branch_test"
SWARM_AUTO_SYNC_ON_MERGE=0 swarm_auto_sync_fleet_async "develop" "optout_test"
sleep 0.3
[ ! -f "$GEORGE_DIR/swarm/auto_sync.log" ]

# 21b. Fires asynchronously for develop in coordinator mode and logs web rebuild notice
swarm_auto_sync_fleet_async "develop" "gitea_pr_999"
for _ in $(seq 1 30); do
    grep -q "web_rebuild_recommended" "$GEORGE_DIR/swarm/auto_sync.log" 2>/dev/null && break
    sleep 0.1
done
grep -q "reason=gitea_pr_999 branch=develop" "$GEORGE_DIR/swarm/auto_sync.log"
grep -q "george-web rebuild recommended on peer(s): Hiram" "$GEORGE_DIR/swarm/auto_sync.log"
echo "AUTO_SYNC_HOOK_OK"
BASH
if [ $? -eq 0 ]; then pass "Post-merge swarm_auto_sync_fleet_async (develop-only, opt-out, non-blocking dispatch & web rebuild notice)"; else fail "Post-merge swarm auto-sync hook"; fi

# ── 22. Termux / Container / Workstation Parity (Tiered pyproject, Ecotype Probe, Capabilities) ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys, tomllib
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "parity_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "termux-phone"
sys.path.insert(0, os.path.join(lodge_dir, "lib/core"))
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

# 22a. pyproject.toml is cleanly tiered (no heavy native wheels in base dependencies)
pp = tomllib.loads(Path(lodge_dir, "pyproject.toml").read_text(encoding="utf-8"))
base_deps = " ".join(pp["project"]["dependencies"]).lower()
for heavy in ("onnxruntime", "pycardano", "pymupdf", "cbor2", "google-colab-cli"):
    assert heavy not in base_deps, f"Heavy native dep {heavy} should be in optional-dependencies, not base"
opt = pp["project"]["optional-dependencies"]
for grp in ("docs", "crypto", "vision", "train", "full"):
    assert grp in opt and len(opt[grp]) >= 2, f"Missing optional-dependencies group: {grp}"

# 22b. reply_timeout_sec default bumped to 1200s
import swarm_dialogue as dl
assert dl.DEFAULT_DIALOGUE_CONFIG["reply_timeout_sec"] == 1200

# 22c. ecotype_probe auto-seed on simulated Termux disables workstation-only modules & preserves explicit overrides
import ecotype_probe as ep
res = ep.auto_seed_manifest(force=True, simulate_termux=True)
assert res["ok"] and res["platform"] == "android_termux"
b = res["builtins"]
for mod in ("sovereign-dex", "sovereign-fund", "sdr-radio-lab", "the-tyler", "smart-home-cast", "docker-sandboxes", "training-lab"):
    assert b[mod]["enabled"] is False, f"Expected {mod} disabled on simulated Termux, got {b[mod]}"

# Explicit operator override survives non-force auto-seed
mp = Path(res["manifest_path"])
doc = json.loads(mp.read_text(encoding="utf-8"))
doc["builtins"]["sovereign-dex"]["enabled"] = True
mp.write_text(json.dumps(doc), encoding="utf-8")
res2 = ep.auto_seed_manifest(force=False, simulate_termux=True)
assert res2["builtins"]["sovereign-dex"]["enabled"] is True, "Explicit operator override must be preserved"
# Re-seed clean Termux manifest for Bash gate test below
ep.auto_seed_manifest(force=True, simulate_termux=True)

# 22d. collect_compute_telemetry includes capabilities array
import swarm_daemon as sd
ct = sd.collect_compute_telemetry(force=True)
assert isinstance(ct.get("capabilities"), list) and "swarm" in ct["capabilities"] and "dialogue" in ct["capabilities"]
print("PARITY_PY_OK")
PY
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/parity_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
export ECOTYPE_MANIFEST="$GEORGE_DIR/ecotype_manifest.json"
mkdir -p "$GEORGE_DIR/cache"

source "$LODGE_DIR/lib/tools/native_tools.sh"
sc=$(native_tools_resolve_profile "social+ops+crypto")

# Workstation-only Tier 2/3 tools MUST be masked on simulated Termux manifest
for blocked in sandbox_exec container_exec service_manage train_forge tyler_lan_census crypto_plan google_home_speak sdr_query; do
    if echo "$sc" | jq -e --arg n "$blocked" 'any(.[]; .function.name == $n)' >/dev/null; then
        echo "FAIL: $blocked leaked through Termux ecotype_manifest.json!" >&2; exit 1
    fi
done

# All 7 Swarm tools + core tools MUST remain mounted on Termux!
for required in swarm_peers swarm_web_search swarm_delegate_task swarm_task_status swarm_task_await swarm_message swarm_sync_peer bash_exec file_read; do
    echo "$sc" | jq -e --arg n "$required" 'any(.[]; .function.name == $n)' >/dev/null
done

# Live swarm_peers output includes caps=[...]
sp_out=$(execute_native_tool "swarm_peers" '{}')
echo "$sp_out" | jq -e '.exit_code == 0 and (.content | contains("caps=["))' >/dev/null
echo "PARITY_BASH_OK"
BASH
if [ $? -eq 0 ]; then pass "Termux/Container/Workstation parity (tiered pyproject, ecotype_probe, docker/train gates, all 7 swarm_* kept, caps heartbeat)"; else fail "Termux/Container/Workstation parity"; fi

# ── 24. Two-Class MQTT Task Execution, Cooperative FIFO & Honest Signal Exit ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys, time
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = os.path.join(tmp_root, "two_class_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = gdir
os.environ["GEORGE_CONFIG_DIR"] = gdir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib", "agents"))
sys.path.insert(0, os.path.join(lodge_dir, "lib", "ipc"))

import swarm_protocol as sp
import swarm_daemon as sd
import lease_manager as lm

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
sp.upsert_peer({"node_id": "Hiram", "ring_id": "CDE5B709", "state": "online", "assigned_rank": 2})
# Seed endpoints.json so _read_primary_local_endpoint resolves slot_0 cleanly
Path(gdir).mkdir(parents=True, exist_ok=True)
(Path(gdir) / "endpoints.json").write_text(
    json.dumps({"endpoints": [{"id": "slot_0", "url": "http://127.0.0.1:8080", "tier": 1, "active": True}]}),
    encoding="utf-8",
)

# 24a. Failback upfront busy check yields cleanly when P100 local human holds GPU lease
l_human = lm.acquire_lease("slot_0", node_id="george", task_id="discord_human_1", priority=100, ttl_sec=60, wait_timeout_sec=1, transport="local")
assert l_human.get("granted"), f"Expected human lease grant: {l_human}"

captured = []
orig_pub = sd.mqtt_publish_signed
def _mock_pub(topic, payload, **kwargs):
    captured.append((topic, payload))
    return True, payload

sd.mqtt_publish_signed = _mock_pub
try:
    t0 = time.monotonic()
    sd._execute_inbound_task(
        frame={
            "task_id": "task_fb_busy_1",
            "kind": "react_task",
            "objective": "Quick research offload",
            "execution_class": "failback",
            "failback_grace_sec": 2,
            "priority": 70,
        },
        sender="Hiram",
        self_node="george",
        exp_ring="CDE5B709",
        reply_base="bl/CDE5B709",
        pub_kwargs={},
        trust_policy="full_trust",
    )
    elapsed = time.monotonic() - t0
finally:
    sd.mqtt_publish_signed = orig_pub
    lm.release_lease("slot_0", node_id="george", task_id="discord_human_1")

assert len(captured) == 1, f"Expected 1 failback reply, got {captured}"
r_topic, r_payload = captured[0]
assert r_payload["ok"] is False and r_payload["status"] == "yielded_to_origin", f"Unexpected failback reply: {r_payload}"
assert r_payload["execution_class"] == "failback"
assert r_payload["error"].startswith("yielded_to_origin:executor_busy_by_george_p100"), f"Unexpected error: {r_payload}"
assert elapsed < 6.0, f"Failback took too long: {elapsed:.2f}s"

# 24b. Originator record_task_result handles yielded_to_origin for BOTH active session & finished session (auto-wake!)
active_ws = Path(tmp_root, "two_class_active_ws")
active_ws.mkdir(parents=True, exist_ok=True)
sd.register_pending_task(
    task_id="task_fb_active_1",
    kind="react_task",
    peer="Hiram",
    ring_id="CDE5B709",
    caller_session_dir=str(active_ws),
    objective="Analyze sensor logs",
    execution_class="failback",
)
rec_a = sd.record_task_result(
    "task_fb_active_1",
    {
        "ok": False,
        "status": "yielded_to_origin",
        "execution_class": "failback",
        "task_id": "task_fb_active_1",
        "kind": "react_task",
        "executor": "Hiram",
        "ring_id": "CDE5B709",
        "elapsed_ms": 2100,
        "error": "yielded_to_origin:preempted_higher_priority",
        "resume_checkpoint": "Checked logs 1-3; remaining: log 4.",
    },
    from_daemon=True,
)
assert rec_a["delivery"] == "injected_active_session" and rec_a["status"] == "yielded_to_origin"
st_a = sd.get_task_status("task_fb_active_1")
assert st_a["status"] == "yielded_to_origin" and st_a["execution_class"] == "failback"

done_ws = Path(tmp_root, "two_class_done_ws")
done_ws.mkdir(parents=True, exist_ok=True)
(done_ws / ".done").touch()
sd.register_pending_task(
    task_id="task_fb_wake_2",
    kind="react_task",
    peer="Hiram",
    ring_id="CDE5B709",
    caller_session_dir=str(done_ws),
    objective="Resume failed-back deep analysis",
    execution_class="failback",
)
woke_calls = []
class _FakeDM:
    def on_inbound_dialogue(self, rec, thread):
        woke_calls.append((rec, thread))
        return "scheduled_wake"

orig_dm = sd._DIALOGUE_MANAGER
sd._DIALOGUE_MANAGER = _FakeDM()
try:
    rec_w = sd.record_task_result(
        "task_fb_wake_2",
        {
            "ok": False,
            "status": "yielded_to_origin",
            "execution_class": "failback",
            "task_id": "task_fb_wake_2",
            "kind": "react_task",
            "executor": "Hiram",
            "ring_id": "CDE5B709",
            "elapsed_ms": 2300,
            "error": "yielded_to_origin:executor_busy_by_Hiram_p100",
            "resume_checkpoint": "Step 1 complete.",
        },
        from_daemon=True,
    )
finally:
    sd._DIALOGUE_MANAGER = orig_dm

assert rec_w["delivery"] == "failback_dialogue_wake" and rec_w["wake_state"] == "scheduled_wake", f"Unexpected wake: {rec_w}"
assert len(woke_calls) == 1, f"Expected DialogueWakeManager wake call, got {woke_calls}"
w_rec, _w_thr = woke_calls[0]
assert w_rec["intent"] == "handoff" and w_rec["urgency"] == "wake" and w_rec["topic_tag"] == "task_failback"
assert "SWARM FAILBACK" in w_rec["message"] and "Step 1 complete." in w_rec["message"]

# 24c. Progress-aware stall watchdog: .waiting_for_lease pauses stall clock; true stall aborts; rc=75 yields checkpoint
ws_wait = Path(gdir) / "workspaces" / "swarm_task_wait_ok_1"
ok1, st1, out1, err1, _det1, _ck1 = sd._run_local_react_task(
    task_id="task_wait_ok_1",
    sender="Hiram",
    ring_id="CDE5B709",
    objective="Wait in FIFO then succeed",
    profile="ops",
    max_turns=5,
    timeout_sec=30,
    next_hop_ttl=1,
    reply_channel="",
    execution_class="serial_wait",
    stall_timeout_sec=2,
    max_wall_sec=15,
    _poll_interval_sec=0.15,
    _custom_bash_cmd='sdir="$GEORGE_DIR/workspaces/$SWARM_TASK_SESSION_ID"; date +%s > "$sdir/.waiting_for_lease"; sleep 2.8; rm -f "$sdir/.waiting_for_lease"; echo "QUEUED_THEN_COMPLETED" > "$sdir/final_reply.txt"; exit 0',
)
assert ok1 is True and st1 == "completed" and "QUEUED_THEN_COMPLETED" in out1, f"FIFO wait falsely stalled: {(ok1, st1, out1, err1)}"

ok2, st2, out2, err2, _det2, _ck2 = sd._run_local_react_task(
    task_id="task_true_stall_2",
    sender="Hiram",
    ring_id="CDE5B709",
    objective="True stall",
    profile="ops",
    max_turns=5,
    timeout_sec=30,
    next_hop_ttl=1,
    reply_channel="",
    execution_class="serial_wait",
    stall_timeout_sec=2,
    max_wall_sec=15,
    _poll_interval_sec=0.15,
    _custom_bash_cmd='sleep 10',
)
assert ok2 is False and st2 == "stalled" and "stalled_no_progress" in err2, f"Expected stall abort: {(ok2, st2, err2)}"

ok3, st3, out3, err3, _det3, ck3 = sd._run_local_react_task(
    task_id="task_mid_yield_3",
    sender="Hiram",
    ring_id="CDE5B709",
    objective="Yield mid-run",
    profile="ops",
    max_turns=5,
    timeout_sec=30,
    next_hop_ttl=1,
    reply_channel="",
    execution_class="failback",
    stall_timeout_sec=5,
    max_wall_sec=15,
    _poll_interval_sec=0.15,
    _custom_bash_cmd='sdir="$GEORGE_DIR/workspaces/$SWARM_TASK_SESSION_ID"; echo "Checkpoint: turn 2 done" > "$sdir/scratchpad.md"; touch "$sdir/.yielded_to_origin"; exit 75',
)
assert ok3 is False and st3 == "yielded_to_origin" and "Checkpoint: turn 2 done" in ck3, f"Expected yield checkpoint: {(ok3, st3, err3, ck3)}"

print("TWO_CLASS_PY_OK")
PY
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/two_class_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/cache"

source "$LODGE_DIR/lib/tools/native_tools.sh"
source "$LODGE_DIR/lib/core/react.sh"

# 24d. Verify swarm_delegate_task schema exposes execution_class & stays excluded from social_untrusted
sc=$(native_tools_resolve_profile "social+ops")
echo "$sc" | jq -e 'any(.[]; .function.name == "swarm_delegate_task" and (.function.parameters.properties.execution_class.enum | index("serial_wait")) != null and (.function.parameters.properties.execution_class.enum | index("failback")) != null)' >/dev/null
untrusted=$(native_tools_resolve_profile "social_untrusted")
if echo "$untrusted" | jq -e 'any(.[]; .function.name == "swarm_delegate_task")' >/dev/null; then
    echo "SECURITY VIOLATION: swarm_delegate_task leaked into social_untrusted!" >&2; exit 1
fi

# 24e. Verify _react_drain_swarm_results_inbox formats yielded_to_origin with failback directive & checkpoint
active_ws="$TMP_ROOT/two_class_active_ws"
echo '[{"role":"system","content":"sys"}]' > "$active_ws/messages.json"
: > "$active_ws/scratchpad.md"
_react_drain_swarm_results_inbox "$active_ws" "$active_ws/messages.json" >/dev/null
jq -e 'length == 2 and (.[1].content | contains("SWARM FAILBACK")) and (.[1].content | contains("remaining: log 4"))' "$active_ws/messages.json" >/dev/null

# 24f. Verify react.sh SIGTERM trap writes Interrupted (TERM) (NEVER Completed!) & updates macro_memory.json
sig_ws="$TMP_ROOT/sigterm_ws"
mkdir -p "$sig_ws"
echo "Turn 3 (Inference)" > "$sig_ws/.phase"
echo '{"status":"IN_PROGRESS","goal":"test"}' > "$sig_ws/macro_memory.json"
date +%s > "$sig_ws/.waiting_for_lease"
bash -c '
    source "'"$LODGE_DIR"'/lib/core/react.sh"
    session_dir="'"$sig_ws"'"
    session_id="sigterm_test_1"
    _REACT_SIGNALLED=""
    _REACT_YIELDED=0
    _REACT_CLEANED=0
    _react_ledger_close() { :; }
    _react_heartbeat_ticker_stop() { :; }
    # Extract and exercise exact trap logic by invoking react_run cleanup pattern via SIGTERM
    _react_session_cleanup() {
        [ "${_REACT_CLEANED:-0}" -eq 1 ] && return 0
        _REACT_CLEANED=1
        rm -f "$session_dir/.waiting_for_lease"
        touch "$session_dir/.done"
        if [ -n "${_REACT_SIGNALLED:-}" ]; then
            echo "Interrupted (${_REACT_SIGNALLED})" > "$session_dir/.phase"
            jq --arg st "INTERRUPTED" "if .status == \"IN_PROGRESS\" then .status = \$st else . end" "$session_dir/macro_memory.json" > "$session_dir/macro_memory.json.tmp" && mv "$session_dir/macro_memory.json.tmp" "$session_dir/macro_memory.json"
        fi
    }
    _react_signal_trap() { _REACT_SIGNALLED="$1"; _react_session_cleanup; exit "$2"; }
    trap "_react_signal_trap TERM 143" TERM
    kill -TERM $$
' && exit 1 || rc=$?
[ "$rc" -eq 143 ]
grep -q "Interrupted (TERM)" "$sig_ws/.phase"
! grep -qi "Completed" "$sig_ws/.phase"
[ ! -f "$sig_ws/.waiting_for_lease" ]
jq -e '.status == "INTERRUPTED"' "$sig_ws/macro_memory.json" >/dev/null

# Also verify real react.sh source contains _react_signal_trap and honest final_reply.txt guard
grep -q '_react_signal_trap TERM 143' "$LODGE_DIR/lib/core/react.sh"
grep -q 'Interrupted (incomplete)' "$LODGE_DIR/lib/core/react.sh"
echo "TWO_CLASS_BASH_OK"
BASH
if [ $? -eq 0 ]; then pass "Two-class MQTT execution (failback yield + DialogueWakeManager re-awaken, serial_wait FIFO stall pause, honest SIGTERM status)"; else fail "Two-class MQTT execution & cooperative FIFO"; fi

# ── 25. Dialogue Cooperative FIFO Leasing, 6-Tuple Unpack & agent_chat hop_ttl >= 1 ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path
from unittest import mock

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
os.environ["GEORGE_DIR"] = os.path.join(tmp_root, "dlg_fifo_node")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "Hiram"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_protocol as sp
import swarm_daemon as sd
import swarm_dialogue as dl

sp.host_swarm("hiram-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="C6D3C88F")
psk = sp.get_ring_psk("C6D3C88F")
dl.reset_dialogue_config()

topic = "bl/C6D3C88F/agent/direct/Hiram"
addr = sp.format_addr("C6D3C88F", sp.derive_node_id_hex("george"))
qos = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)
in_payload = dl.build_dialogue_payload(
    message="Shift check-in from george (commit:467c9ce): any divergences?",
    to="Hiram", agent="george", thread_id="dlg_fifo_6tuple_1",
    turn_index=1, max_thread_messages=4, intent="checkin", urgency="batch",
    topic_tag="checkin", context_refs=["commit:467c9ce"],
)
f_in = sp.sign_frame(in_payload, psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos)
h = sd.handle_inbound_message(topic, json.dumps(f_in), cluster_id="hiram-lodge", self_node="Hiram")
assert h["handled"] and h["thread_id"] == "dlg_fifo_6tuple_1", f"unexpected handle result: {h}"

# 25a. Verify process_thread_reply unpacks 6-tuple, passes P30 + execution_class='failback' + NO held_lease_endpoint,
#      and defers cleanly on yielded_to_origin WITHOUT advancing cursor or consuming daily turn budget!
seen_kwargs = []
def _yield_runner_6tuple(**kwargs):
    seen_kwargs.append(kwargs)
    return False, "yielded_to_origin", "", "yielded_to_origin:preempted_higher_priority", "", "ckpt"

published = []
def _mock_pub(*, peer, ring_id, payload):
    published.append(payload)
    return True, {**payload, "sender": "Hiram", "seq": 101}

r_yield = dl.process_thread_reply("dlg_fifo_6tuple_1", runner_fn=_yield_runner_6tuple, publish_fn=_mock_pub, force=True)
assert r_yield["ok"] is True and r_yield.get("deferred") is True
assert r_yield["reason"].startswith("yielded_to_origin:")
assert len(published) == 0
assert seen_kwargs[0]["execution_class"] == "failback"
assert seen_kwargs[0]["priority"] == 30
assert "held_lease_endpoint" not in seen_kwargs[0]
assert dl._get_thread_cursor("dlg_fifo_6tuple_1") == 0, "cursor must NOT advance on cooperative yield!"
ok_b, _, b_info = dl.check_and_consume_budget(peer="george", dry_run=True)
assert ok_b and b_info["used_24h"] == 0, "daily budget must NOT burn on cooperative yield!"

# 25b. Next retry with 6-tuple completed succeeds & publishes!
def _ok_runner_6tuple(**kwargs):
    return True, "completed", "Hiram aligned on commit:7e3758e with Vision+MTP active.\n[DIALOGUE_ACTION: close]", "", "", ""

r_ok = dl.process_thread_reply(
    "dlg_fifo_6tuple_1",
    runner_fn=_ok_runner_6tuple,
    publish_fn=_mock_pub,
    journal_writer=lambda txt: (True, ""),
    discord_poster=lambda txt: (True, ""),
    force=True,
)
assert r_ok["ok"] is True and r_ok["intent"] == "closure" and len(published) == 1
assert dl._get_thread_cursor("dlg_fifo_6tuple_1") > 0

# 25c. Verify agent_chat floors hop_ttl >= 1 even when SWARM_HOP_TTL=0 in env (never dropped as hop_ttl_exhausted!)
os.environ["SWARM_HOP_TTL"] = "0"
try:
    with mock.patch.object(sd.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
        ok_p, signed_chat = sd.mqtt_publish_signed(
            "bl/C6D3C88F/agent/direct/george",
            {"type": "agent_chat", "to": "george", "message": "Reply from inside hop_ttl=0 turn"},
            ring_id="C6D3C88F",
        )
    assert ok_p is True
    dec_qos = sp.decode_qos_tag(signed_chat["qos_tag"])
    assert dec_qos["hop_ttl"] >= 1, f"expected hop_ttl >= 1 for agent_chat, got {dec_qos}"
finally:
    os.environ.pop("SWARM_HOP_TTL", None)

print("DIALOGUE_FIFO_6TUPLE_HOPTTL_OK")
PY
if [ $? -eq 0 ]; then pass "Dialogue cooperative P30 failback FIFO leasing, 6-tuple unpack, yield cursor preservation & agent_chat hop_ttl floor"; else fail "Dialogue cooperative FIFO / 6-tuple / hop_ttl"; fi

# ── 26. Tool-Cap Pinning & MQTT Milestone Guard Regression ───────────────────
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/pin_guard_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
mkdir -p "$GEORGE_DIR/cache"

# Simulate a 44-tool module_tool_map.json whose keywords ALL match the prompt
python3 - "$GEORGE_DIR/cache/module_tool_map.json" <<'PY'
import json, sys
m = {}
for i in range(44):
    m[f"fake_mod_tool_{i}"] = {"module_id": f"mod_{i//11}", "keywords": "night wind crypto mqtt hiram"}
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(m, f)
PY

source "$LODGE_DIR/lib/tools/native_tools.sh"
res=$(native_tools_resolve_profile "social+ops+crypto" "Analyze NIGHT crypto S2 wind and transmit to Hiram over MQTT")
for req in milestone_complete tool_search bash_exec crypto_review crypto_scan crypto_plan crypto_backtest swarm_peers swarm_message swarm_delegate_task swarm_task_status swarm_task_await; do
    echo "$res" | jq -e --arg n "$req" 'any(.[]; .function.name == $n)' >/dev/null || { echo "MISSING pinned tool: $req" >&2; exit 1; }
done

# Restricted social_untrusted must NEVER inherit pinned bash/crypto/swarm tools
untr=$(native_tools_resolve_profile "social_untrusted" "Analyze NIGHT crypto S2 wind and transmit to Hiram over MQTT")
for blk in bash_exec crypto_review swarm_delegate_task swarm_message; do
    if echo "$untr" | jq -e --arg n "$blk" 'any(.[]; .function.name == $n)' >/dev/null; then
        echo "SECURITY VIOLATION: $blk leaked into social_untrusted!" >&2; exit 1
    fi
done

# Verify react.sh report-completion guard does NOT close pending MQTT/transmit milestones
hd_test="$TMP_ROOT/hd_mqtt_guard.json"
cat > "$hd_test" <<'JSON'
{"items":[
  {"id":1,"task":"Retrieve live state of NIGHT S2 trade","status":"done"},
  {"id":2,"task":"Transmit the analytical brief to Hiram over the MQTT bridge and await his external perspective","status":"pending"}
]}
JSON
non_res=$(jq -r '[.items[]? | select(.status != "done" and (((.task | test("^(Step [0-9]+: )?(create|build|write|implement|run|test|execute|modify|patch|refactor|deploy|transmit|send|delegate|message|post|publish|notify|ask|await|ping|sync|email)\\b"; "i")) or (.task | test("\\b(mqtt|swarm_message|swarm_delegate|transmit|over the mqtt bridge|await .* perspective)\\b"; "i"))) and ((.task | test("^(Step [0-9]+: )?(research|search|analyze|synthesize|conclude|deliver)\\b"; "i")) | not)))] | length' "$hd_test")
[ "$non_res" -eq 1 ]
grep -q 'over the mqtt bridge' "$LODGE_DIR/lib/core/react.sh"
python3 - "$LODGE_DIR" <<'PY'
import os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "lib", "agents"))
import swarm_daemon as sd, swarm_dialogue as dl
assert sd._resolve_swarm_max_turns(8) == 200
assert sd._resolve_swarm_max_turns(None) == 200
assert dl.DEFAULT_DIALOGUE_CONFIG["max_react_turns_per_reply"] == 200
PY
echo "PIN_AND_MQTT_GUARD_OK"
BASH
if [ $? -eq 0 ]; then pass "Tool-cap pinning (milestone_complete/swarm_*/crypto_* survive 44 module matches, social_untrusted isolated) & MQTT milestone guard"; else fail "Tool-cap pinning & MQTT milestone guard"; fi

# ── 27. Idle Living & William James Curiosity Engine (Miners, Profiles, Recall Seeding, LoRA & DM) ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "curiosity_node"
gdir.mkdir(parents=True, exist_ok=True)
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["RECALL_DB"] = str(gdir / "recall.db")
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "George"
os.environ.pop("SWARM_CURIOSITY_PROFILE", None)
sys.path.insert(0, os.path.join(lodge_dir, "lib", "agents"))

import swarm_protocol as sp
import swarm_dialogue as dl
import swarm_curiosity as sc

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
dl.reset_dialogue_config()

# 27a. Schedule profile switcher & circadian hours
for p in ("rhythmic", "high_activity", "balanced_shift", "circadian", "off"):
    r = sc.set_schedule_profile(p)
    assert r["ok"] and r["profile"] == p, f"profile set failed: {r}"
bad_p = sc.set_schedule_profile("bogus_mode")
assert not bad_p["ok"]
sc.set_schedule_profile("high_activity")
assert dl.load_dialogue_config()["daily_turn_budget"] == 72
sc.set_schedule_profile("rhythmic")
assert dl.load_dialogue_config()["daily_turn_budget"] == 36

# 27b. Seed synthetic recall.db with fading William James scene, cross-day tag tension & failed terminal outcome
db_path = gdir / "recall.db"
con = sqlite3.connect(str(db_path))
con.executescript(Path(lodge_dir, "data", "schemas", "recall.sql").read_text(encoding="utf-8"))
with con:
    c1 = con.execute(
        "INSERT INTO chunks (source, section, content, filepath, indexed_at) VALUES (?,?,?,?,?)",
        ("memory:arch_1", "MQTT Failback Architecture", "Detailed architecture note about cooperative per-turn P30 failback leasing and how George yields GPU locks cleanly to human P100 requests across all rings.", "docs/arch.md", "2026-11-20T10:00:00Z"),
    ).lastrowid
    s1 = con.execute(
        "INSERT INTO scenes (chunk_id, ts, provenance_channel, provenance_user, tier, salience, content, link_count, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (c1, "2026-11-20T10:00:00Z", "cli", "dave", "fading", 0.72, "Detailed architecture note about cooperative per-turn P30 failback leasing and how George yields GPU locks cleanly to human P100 requests across all rings.", 0, "2026-11-20T10:00:00Z"),
    ).lastrowid
    con.execute("INSERT INTO scene_tags (scene_id, tag, tag_class) VALUES (?, 'mqtt_failback', 'topic')", (s1,))

    c2 = con.execute(
        "INSERT INTO chunks (source, section, content, filepath, indexed_at) VALUES (?,?,?,?,?)",
        ("memory:arch_2", "MQTT Failback Followup", "Follow-up benchmark showing cooperative per-turn leasing reduced human latency by 94 percent during heavy peer debates on RTX GPUs.", "docs/arch2.md", "2026-11-26T14:00:00Z"),
    ).lastrowid
    s2 = con.execute(
        "INSERT INTO scenes (chunk_id, ts, provenance_channel, provenance_user, tier, salience, content, link_count, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (c2, "2026-11-26T14:00:00Z", "cli", "dave", "vivid", 0.85, "Follow-up benchmark showing cooperative per-turn leasing reduced human latency by 94 percent during heavy peer debates on RTX GPUs.", 1, "2026-11-26T14:00:00Z"),
    ).lastrowid
    con.execute("INSERT INTO scene_tags (scene_id, tag, tag_class) VALUES (?, 'mqtt_failback', 'topic')", (s2,))

    con.execute(
        "INSERT INTO task_terminal_outcomes (task_boundary, outcome_class, reason_code, recorded_at) VALUES ('tb_stall_99', 'STALL', 'watchdog_timeout', '2026-11-27T12:00:00Z')"
    )
con.close()

# Create a recent non-swarm dossier for Miner 3
mem_dir = gdir / "memories"
mem_dir.mkdir(parents=True, exist_ok=True)
(mem_dir / "research_cardano.md").write_text("# Cardano Liquidity\nObserved NIGHT pool fee depth shifts during high volatility.\n", encoding="utf-8")

# Run miners + operator seed priority + dedupe
m1 = sc.mine_curiosity_sparks()
assert m1["ok"] and m1["added"] >= 2, f"Expected mined sparks: {m1}"
m2 = sc.mine_curiosity_sparks()
assert m2["ok"] and m2["added"] == 0 and m2["deduped"] >= 2, f"Expected cooldown/dedupe on second mine: {m2}"

op_seed = sc.seed_spark(
    "Audit our P30 failback grace window against commit:b8c58f6b and lib/agents/swarm_curiosity.py",
    source="operator",
    template="peer_review",
    topic_tag="architecture",
    context_refs=["commit:b8c58f6b"],
)
assert op_seed["ok"] and not op_seed["deduped"]
st_q = sc.get_curiosity_status()
assert st_q["pending"][0]["operator_seeded"] is True, "Operator seed must sort to top of queue!"

# 27c. Peer-First dispatch when an idle peer is online
dispatched_frames = []
def _mock_pub_peer(topic, payload, **kwargs):
    dispatched_frames.append((topic, payload))
    return True, {**payload, "sender": "George", "seq": 501}

res_peer = sc.maybe_run_curiosity_cycle(
    force=True,
    publish_fn=_mock_pub_peer,
    peers_summary_fn=lambda: {
        "recommended_heavy_peer": "Hiram",
        "peers": [{"node_id": "Hiram", "state": "online", "active_tasks_count": 0}],
    },
)
assert res_peer["ok"] and res_peer["mode"] == "peer_mqtt" and res_peer["peer"] == "Hiram", f"Peer-first failed: {res_peer}"
assert len(dispatched_frames) == 1
assert dispatched_frames[0][1]["meta"]["is_curiosity"] is True
assert dispatched_frames[0][1]["meta"]["operator_seeded"] is True

# 27d. Solo fallback + P100 yield requeue + yield backoff
yield_res = sc.maybe_run_curiosity_cycle(
    force=True,
    peers_summary_fn=lambda: {"peers": []},
    runner_fn=lambda **kw: (False, "yielded_to_origin", "", "preempted_p100", "", ""),
)
assert yield_res["ok"] is False and yield_res["status"] == "yielded_to_origin" and yield_res["requeued"] is True
# Without force, yield backoff must defer!
backoff_res = sc.maybe_run_curiosity_cycle(force=False, peers_summary_fn=lambda: {"peers": []})
assert backoff_res["ok"] and backoff_res.get("skipped") and backoff_res["reason"] == "yield_backoff_active"

# 27e. Solo fallback completion -> William James recall.db seeding + cold scene reinstatement + flow cache invalidation + LoRA trace redaction + Owner DM
flow_cache = gdir / "cache" / "flow"
flow_cache.mkdir(parents=True, exist_ok=True)
(flow_cache / "specious_present.json").write_text('{"stale":true}', encoding="utf-8")

# Force a spark linked to fading scene s1
sc.seed_spark(
    f"Re-verify scene:{s1} on P30 failback leasing with file:lib/agents/swarm_curiosity.py",
    source="operator",
    source_scene_id=s1,
    context_refs=[f"scene:{s1}", "file:lib/agents/swarm_curiosity.py"],
    topic_tag="mqtt_failback",
)
dms = []
journals = []
solo_res = sc.maybe_run_curiosity_cycle(
    force=True,
    peers_summary_fn=lambda: {"peers": []},
    runner_fn=lambda **kw: (
        True,
        "completed",
        f"Verified scene:{s1} against file:lib/agents/swarm_curiosity.py and commit:b8c58f6b. Secret test sk-1234567890abcdefghij and 192.168.1.99 must be redacted.",
        "",
        "",
        "",
    ),
    journal_writer=lambda txt: (journals.append(txt) or True, ""),
    owner_dm_sender=lambda txt: (dms.append(txt) or True, ""),
)
assert solo_res["ok"] and solo_res["mode"] == "solo" and solo_res["grounded"] is True, f"Solo failed: {solo_res}"
assert solo_res["memory_promoted"] is True and Path(solo_res["memory_path"]).is_file()
assert solo_res["scene_id"] is not None and solo_res["reinstated_scene_id"] == s1
assert solo_res["lora_trace_exported"] is True
assert solo_res["owner_dm_sent"] is True and len(dms) == 1
assert len(journals) == 1
assert not (flow_cache / "specious_present.json").exists(), "Layer-2 flow cache must be invalidated after seeding!"

# Verify recall.db vivid scene + tags + reinstated cold scene s1!
con = sqlite3.connect(str(db_path))
reinstated_row = con.execute("SELECT tier, link_count, salience FROM scenes WHERE scene_id = ?", (s1,)).fetchone()
assert reinstated_row[0] == "vivid" and reinstated_row[1] == 1 and reinstated_row[2] >= 0.78, f"Reinstatement failed: {reinstated_row}"
new_sc = con.execute("SELECT tier, salience, provenance_channel FROM scenes WHERE scene_id = ?", (solo_res["scene_id"],)).fetchone()
assert new_sc[0] == "vivid" and new_sc[1] >= 0.85 and new_sc[2] == "curiosity_solo"
tags = {r[0] for r in con.execute("SELECT tag FROM scene_tags WHERE scene_id = ?", (solo_res["scene_id"],)).fetchall()}
assert "curiosity" in tags and "mqtt_failback" in tags, f"Missing scene_tags: {tags}"
con.close()

# Verify LoRA trace redaction + export_lora_dataset.py ingestion
tpath = gdir / "training" / "curiosity_traces.jsonl"
raw_trace = tpath.read_text(encoding="utf-8")
assert "sk-1234567890abcdefghij" not in raw_trace and "[REDACTED_KEY]" in raw_trace
assert "192.168.1.99" not in raw_trace and "[REDACTED_PRIVATE_IP]" in raw_trace
# Verify extended OPSEC redaction (PEM key, JWT, cborHex, Tailscale CGNAT IP)
_pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
_pem_end = "-----END " + "PRIVATE KEY-----"
_fake_jwt = "eyJhbGci" + "OiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "abc123def456ghi789"
opsec_sample = (
    f"{_pem_begin}\nabc123\n{_pem_end} "
    f"{_fake_jwt} "
    '{"cborHex":"5820abcdef0123456789abcdef0123456789abcdef0123456789"} 100.77.12.34'
)
opsec_clean = sc._redact_text(opsec_sample)
assert "[REDACTED_PRIVATE_KEY]" in opsec_clean and "[REDACTED_JWT]" in opsec_clean
assert "[REDACTED_CBORHEX]" in opsec_clean and "[REDACTED_PRIVATE_IP]" in opsec_clean
assert "100.77.12.34" not in opsec_clean and "5820abcdef" not in opsec_clean

ds_out = Path(tmp_root) / "curiosity_lora_ds"
exp_r = subprocess.run(
    [sys.executable, os.path.join(lodge_dir, "scripts", "training", "export_lora_dataset.py"), "--george-dir", str(gdir), "--out", str(ds_out)],
    capture_output=True, text=True, check=False,
)
assert exp_r.returncode == 0, f"export_lora_dataset failed: {exp_r.stderr}"
ep_all = (ds_out / "episodes_all.jsonl").read_text(encoding="utf-8")
assert '"source": "swarm_curiosity"' in ep_all and "sk-1234567890abcdefghij" not in ep_all

# 27f. Echo-Chamber Guard: ungrounded curiosity thread MUST NOT promote memory, recall.db, LoRA, or Owner DM!
ung_tid = "dlg_ungrounded_cur_1"
dl.record_dialogue_turn(
    direction="outbound",
    frame={"thread_id": ung_tid, "sender": "George", "to": "Hiram", "turn_index": 1, "max_thread_messages": 4, "intent": "debate", "message": "I wonder if philosophy is neat?", "meta": {"is_curiosity": True, "operator_seeded": False}},
    ring_id="CDE5B709",
)
dl.record_dialogue_turn(
    direction="inbound",
    frame={"thread_id": ung_tid, "sender": "Hiram", "to": "George", "turn_index": 2, "max_thread_messages": 4, "intent": "closure", "message": "Yes, philosophy is quite neat indeed.", "meta": {"is_curiosity": True}},
    ring_id="CDE5B709",
)
ung_dms = []
ung_cons = dl.consolidate_closed_thread(ung_tid, journal_writer=lambda t: (True, ""), discord_poster=lambda t: (ung_dms.append(t) or True, ""))
assert ung_cons["ok"] and ung_cons["grounded"] is False and ung_cons["memory_promoted"] is False
assert ung_cons["scene_id"] is None and ung_cons["lora_trace_exported"] is False
assert ung_cons["discord_summarized"] is False and len(ung_dms) == 0, f"Ungrounded thread leaked DM: {ung_cons}"

# 27g. Single-Owner-DM Guard + Foreign source_scene_id Isolation + 2-Turn Peer LoRA Trace Export!
gdir_w = Path(tmp_root) / "curiosity_worker_node"
gdir_w.mkdir(parents=True, exist_ok=True)
os.environ["GEORGE_DIR"] = str(gdir_w)
os.environ["RECALL_DB"] = str(gdir_w / "recall.db")
os.environ["LODGE_NODE_NAME"] = "Hiram"
# Seed a local fading scene #1 on Hiram to prove George's remote source_scene_id=1 does NOT reinstate Hiram's scene #1!
con_w = sqlite3.connect(str(gdir_w / "recall.db"))
con_w.executescript(Path(lodge_dir, "data", "schemas", "recall.sql").read_text(encoding="utf-8"))
with con_w:
    wc1 = con_w.execute(
        "INSERT INTO chunks (source, section, content, filepath, indexed_at) VALUES ('m:w','W','Unrelated local Hiram scene content long enough','x.md','2026-11-20T00:00:00Z')"
    ).lastrowid
    ws1 = con_w.execute(
        "INSERT INTO scenes (chunk_id, ts, provenance_channel, provenance_user, tier, salience, content, link_count, created_at) VALUES (?, '2026-11-20T00:00:00Z', 'cli', 'hiram', 'fading', 0.5, 'Unrelated local Hiram scene content long enough', 0, '2026-11-20T00:00:00Z')",
        (wc1,),
    ).lastrowid
con_w.close()

sp.join_swarm(cluster_id="blue-lodge", broker="tls://127.0.0.1:8883", psk="a" * 64, coordinator_id="George", ring_id="CDE5B709", tls_mode="mtls")
dl.reset_dialogue_config()
w_tid = "dlg_worker_nodup_1"
dl.record_dialogue_turn(
    direction="inbound",
    frame={"thread_id": w_tid, "sender": "George", "to": "Hiram", "turn_index": 1, "max_thread_messages": 4, "intent": "debate", "message": "Check commit:b8c58f6b", "context_refs": ["commit:b8c58f6b"], "meta": {"is_curiosity": True, "operator_seeded": True, "source_scene_id": ws1, "source_scene_node": "George"}},
    ring_id="CDE5B709",
)
dl.record_dialogue_turn(
    direction="outbound",
    frame={"thread_id": w_tid, "sender": "Hiram", "to": "George", "turn_index": 2, "max_thread_messages": 4, "intent": "closure", "message": "Confirmed commit:b8c58f6b is clean.", "meta": {"is_curiosity": True}},
    ring_id="CDE5B709",
)
worker_dms = []
w_cons = dl.consolidate_closed_thread(w_tid, journal_writer=lambda t: (True, ""), discord_poster=lambda t: (worker_dms.append(t) or True, ""))
assert w_cons["ok"] and w_cons["grounded"] is True and w_cons["memory_promoted"] is True
assert w_cons["lora_trace_exported"] is True, f"2-turn grounded peer dialogue MUST export LoRA trace: {w_cons}"
assert w_cons["reinstated_scene_id"] is None, f"Foreign source_scene_id must NEVER reinstate local scene: {w_cons}"
assert w_cons["discord_summarized"] is False and len(worker_dms) == 0, f"Worker node double-DMed owner: {w_cons}"
con_w = sqlite3.connect(str(gdir_w / "recall.db"))
assert con_w.execute("SELECT tier, link_count FROM scenes WHERE scene_id=?", (ws1,)).fetchone() == ("fading", 0)
con_w.close()

# Phase 3 audit checks: config_warnings on unknown profile, non-blocking cycle lock, leading-dash topic
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["RECALL_DB"] = str(gdir / "recall.db")
os.environ["LODGE_NODE_NAME"] = "George"
sp._atomic_write_json(sc._config_path(), {"profile": "future_v9_profile"})
warn_st = sc.get_curiosity_status()
assert warn_st["profile"] == "rhythmic" and len(warn_st.get("config_warnings") or []) == 1, f"Missing config_warnings: {warn_st}"
sc.set_schedule_profile("rhythmic")

import fcntl as _fcntl
lpf = sc._swarm_dir() / ".curiosity_cycle.lock"
with open(lpf, "a+", encoding="utf-8") as _lf:
    _fcntl.flock(_lf.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    try:
        nb_res = sc.maybe_run_curiosity_cycle(force=True)
        assert nb_res["ok"] and nb_res.get("skipped") and nb_res["reason"] == "curiosity_cycle_already_running", f"Expected non-blocking skip: {nb_res}"
    finally:
        _fcntl.flock(_lf.fileno(), _fcntl.LOCK_UN)

dash_r = subprocess.run(
    [sys.executable, os.path.join(lodge_dir, "lib", "agents", "swarm_daemon.py"), "curiosity-seed", "--topic=--check leading dash safety on commit:deebd8c6"],
    capture_output=True, text=True, check=False,
)
assert dash_r.returncode == 0 and json.loads(dash_r.stdout).get("ok") is True, f"Leading-dash topic failed: {dash_r.stderr}"

# Regression: stale .yielded_to_origin in retried workspace must NEVER discard a newly completed reply!
import swarm_daemon as sd_mod
stale_tid = "dlg_stale_yield_retry_1"
stale_ws = Path(gdir) / "workspaces" / f"swarm_{stale_tid}"
stale_ws.mkdir(parents=True, exist_ok=True)
(stale_ws / ".yielded_to_origin").touch()
ok_st, st_st, out_st, err_st, _, _ = sd_mod._run_local_react_task(
    task_id=stale_tid,
    sender="Hiram",
    ring_id="CDE5B709",
    objective="Test stale yield cleanup",
    profile="ops",
    max_turns=200,
    timeout_sec=30,
    next_hop_ttl=0,
    reply_channel="",
    execution_class="failback",
    _poll_interval_sec=0.1,
    _custom_bash_cmd='sdir="$GEORGE_DIR/workspaces/$SWARM_TASK_SESSION_ID"; [ "$SWARM_CURIOSITY_EXPLORE" = "1" ] && echo "FRESH_COMPLETED_REPLY" > "$sdir/final_reply.txt" && exit 0',
)
assert ok_st is True and st_st == "completed" and "FRESH_COMPLETED_REPLY" in out_st, f"Stale yield marker poisoned retry: {(ok_st, st_st, out_st, err_st)}"

# Regression: dialogue framing must NOT conflate peer exchange messages with ReAct turns, and stopword 'your' must be excluded
tpl_doc = dl.load_templates()
fr_txt = tpl_doc.get("receiving_system_framing") or ""
assert "peer exchange message" in fr_txt and "{max_react_turns}" in fr_txt and "turn {next_turn} of" not in fr_txt
assert "your" in sc._NOISY_TAGS and "this" in sc._NOISY_TAGS and "thread" in sc._NOISY_TAGS

# 27h. Circadian overnight gating: 02:00 local runs 1 pre_sleep_reflection then skips until waking hours
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["RECALL_DB"] = str(gdir / "recall.db")
os.environ["LODGE_NODE_NAME"] = "George"
sc.set_schedule_profile("circadian")
sc.seed_spark("Nightly check on commit:b8c58f6b", source="operator", context_refs=["commit:b8c58f6b"])
sc.seed_spark("Second night spark on commit:b8c58f6b", source="operator", context_refs=["commit:b8c58f6b"])
# Clear state timers to test circadian gate directly
sp._atomic_write_json(sc._state_path(), {})
night_dt = dt.datetime(2026, 11, 28, 2, 15)
n1 = sc.maybe_run_curiosity_cycle(
    force=False,
    now_dt=night_dt,
    peers_summary_fn=lambda: {"peers": []},
    runner_fn=lambda **kw: (True, "completed", "Nightly reflection anchored at commit:b8c58f6b.", "", "", ""),
    journal_writer=lambda t: (True, ""),
    owner_dm_sender=lambda t: (True, ""),
)
assert n1["ok"] and not n1.get("skipped") and n1["mode"] == "solo", f"Expected first circadian reflection: {n1}"
# Fast-forward last_run_at so only circadian_quiet_hours blocks the second run
st_n = sp._read_json(sc._state_path(), {})
st_n["last_run_at"] = 1
sp._atomic_write_json(sc._state_path(), st_n)
n2 = sc.maybe_run_curiosity_cycle(force=False, now_dt=night_dt, peers_summary_fn=lambda: {"peers": []})
assert n2["ok"] and n2.get("skipped") and n2["reason"] == "circadian_quiet_hours", f"Expected circadian quiet skip: {n2}"

# 27i. swarm_daemon.py curiosity-* CLI subcommands smoke check
for cmd in (
    ["curiosity-status"],
    ["curiosity-profile", "--profile", "balanced_shift"],
    ["curiosity-pause"],
    ["curiosity-resume"],
    ["curiosity-queue"],
    ["curiosity-traces"],
):
    cr = subprocess.run([sys.executable, os.path.join(lodge_dir, "lib", "agents", "swarm_daemon.py"), *cmd], capture_output=True, text=True, check=False)
    assert cr.returncode == 0 and json.loads(cr.stdout).get("ok") is True, f"CLI {cmd} failed: {cr.stderr} {cr.stdout}"

print("CURIOSITY_ENGINE_OK")
PY
if [ $? -eq 0 ]; then pass "Idle Living & William James Curiosity Engine (4 profiles, 4 miners, recall.db seeding & reinstatement, LoRA export/redaction, echo guard & single Owner DM)"; else fail "Idle Living & William James Curiosity Engine"; fi

# ── 28. Curiosity Engine CLI/REPL, Rust API Routes & Pure-DOM Fabric Console Tab 5 ──
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"; TMP_ROOT="$2"
export GEORGE_DIR="$TMP_ROOT/curiosity_cli_node"
export GEORGE_CONFIG_DIR="$GEORGE_DIR"
export RECALL_DB="$GEORGE_DIR/recall.db"
export LODGE_NODE_NAME="George"
mkdir -p "$GEORGE_DIR/swarm"

source "$LODGE_DIR/commands/swarm.sh"

# Test /swarm curiosity REPL subcommands end-to-end
st=$(_cmd_swarm "curiosity status")
echo "$st" | jq -e '.ok == true and .profile == "rhythmic"' >/dev/null

pr=$(_cmd_swarm "curiosity profile circadian")
echo "$pr" | jq -e '.ok == true and .profile == "circadian"' >/dev/null

sd=$(_cmd_swarm "curiosity seed Audit William James recall reinstatement against commit:ebe04dbc")
echo "$sd" | jq -e '.ok == true and .spark.operator_seeded == true' >/dev/null

qu=$(_cmd_swarm "curiosity queue 5")
echo "$qu" | jq -e '.ok == true and .pending_count >= 1' >/dev/null

ps_out=$(_cmd_swarm "curiosity pause")
echo "$ps_out" | jq -e '.ok == true and .paused == true' >/dev/null

rs_out=$(_cmd_swarm "curiosity resume")
echo "$rs_out" | jq -e '.ok == true and .paused == false' >/dev/null

tr_out=$(_cmd_swarm "curiosity traces 5")
echo "$tr_out" | jq -e '.ok == true' >/dev/null

# Verify Rust routes wired and fabric.js syntax valid
grep -q '/api/swarm/curiosity' "$LODGE_DIR/web/src/routes/mod.rs"
grep -q 'post_swarm_curiosity_profile' "$LODGE_DIR/web/src/routes/fabric.rs"
grep -q 'IDLE LIVING & WILLIAM JAMES CURIOSITY ENGINE' "$LODGE_DIR/web/static/js/fabric.js"
# Verify native_tools.sh skips false-positive remediation on ephemeral bash_exec <stdin>/<string> typos & curiosity runs
grep -q 'SWARM_CURIOSITY_EXPLORE:-0' "$LODGE_DIR/lib/tools/native_tools.sh"
grep -q '<stdin>' "$LODGE_DIR/lib/tools/native_tools.sh"
if command -v node >/dev/null 2>&1; then
    node --check "$LODGE_DIR/web/static/js/fabric.js"
fi
echo "CURIOSITY_CLI_UI_OK"
BASH
if [ $? -eq 0 ]; then pass "Curiosity Engine CLI/REPL (/swarm curiosity *), Rust API routes & pure-DOM Fabric Console Tab 5"; else fail "Curiosity Engine CLI/REPL & Tab 5 UI"; fi

# ── 29. Swarm Audit Hardening: Active Model Telemetry, Dialogue Double-Send Guard & Fiction Dossier Filter ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys, time
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "audit_hardening_node"
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "Hiram"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_protocol as sp
import swarm_daemon as sd
import swarm_dialogue as dl
import swarm_curiosity as sc

# 29a. collect_compute_telemetry prefers .george/models/active_profile.json over stale endpoints.json
(gdir / "models" / "profiles").mkdir(parents=True, exist_ok=True)
(gdir / "endpoints.json").write_text(json.dumps({
    "endpoints": {
        "local": {
            "enabled": True,
            "kind": "local_managed",
            "model": "gemma-4-31b-it-ud-q4_k_xl",
            "context_window": 32768,
            "benchmark": {"tok_per_sec": 19.5, "ttft_ms": 420.0},
        }
    }
}), encoding="utf-8")
(gdir / "models" / "active_profile.json").write_text(json.dumps({
    "name": "qwen3.8-27b-ud-q4_k_xl",
    "runtime": "k8s",
}), encoding="utf-8")
(gdir / "models" / "profiles" / "qwen3.8-27b-ud-q4_k_xl.json").write_text(json.dumps({
    "name": "qwen3.8-27b-ud-q4_k_xl",
    "server": {"ctx": 98304},
}), encoding="utf-8")

tel = sd.collect_compute_telemetry(force=True)
assert tel["active_model"] == "qwen3.8-27b-ud-q4_k_xl", f"Expected active_profile model, got {tel['active_model']}"
assert tel["context_window"] == 98304, f"Expected profile ctx 98304, got {tel['context_window']}"
assert tel["tok_per_sec"] is None, f"Stale gemma benchmark should not leak onto qwen3.8: {tel['tok_per_sec']}"

# 29b. process_thread_reply double-send guard: if ReAct agent already published on thread_id via swarm_message,
#      do NOT publish a second duplicate frame!
sp.host_swarm("hiram-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="C6D3C88F")
psk = sp.get_ring_psk("C6D3C88F")
dl.reset_dialogue_config()

topic = "bl/C6D3C88F/agent/direct/Hiram"
addr = sp.format_addr("C6D3C88F", sp.derive_node_id_hex("george"))
qos = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)
in_payload = dl.build_dialogue_payload(
    message="Verify double-send guard on commit:105ab90.",
    to="Hiram", agent="george", thread_id="dlg_double_send_guard_1",
    turn_index=1, max_thread_messages=4, intent="question", urgency="batch",
    topic_tag="audit", context_refs=["commit:105ab90"],
)
f_in = sp.sign_frame(in_payload, psk=psk, sender="george", topic=topic, ring_id="C6D3C88F", addr=addr, qos_tag=qos)
sd.handle_inbound_message(topic, json.dumps(f_in), cluster_id="hiram-lodge", self_node="Hiram")

published_frames = []
def _spy_publish(*, peer, ring_id, payload):
    published_frames.append(payload)
    return True, {**payload, "sender": "Hiram", "seq": 202}

def _runner_that_already_called_swarm_message(**kwargs):
    # Simulate ReAct agent invoking swarm_message tool directly mid-turn
    out_p = dl.build_dialogue_payload(
        message="Already sent directly via swarm_message tool.",
        to="george", agent="Hiram", thread_id="dlg_double_send_guard_1",
        turn_index=2, max_thread_messages=4, intent="closure", urgency="passive",
        expects_reply=False, topic_tag="audit",
    )
    out_p["sender"] = "Hiram"
    out_p["seq"] = 201
    dl.record_dialogue_turn(direction="outbound", frame=out_p, ring_id="C6D3C88F", channel="direct")
    return True, "completed", "I have sent the reply to george.", "", "", ""

res_ds = dl.process_thread_reply(
    "dlg_double_send_guard_1",
    runner_fn=_runner_that_already_called_swarm_message,
    publish_fn=_spy_publish,
    journal_writer=lambda txt: (True, ""),
    discord_poster=lambda txt: (True, ""),
    force=True,
)
assert res_ds["ok"] is True and res_ds.get("already_published_in_turn") is True, f"Expected double-send guard: {res_ds}"
assert len(published_frames) == 0, f"Double-send guard failed — published duplicate frame: {published_frames}"
assert dl._get_thread_cursor("dlg_double_send_guard_1") > 0, "Cursor must advance after in-turn publish"
assert res_ds["intent"] == "closure" and res_ds["consolidation"] is not None, f"Expected closure consolidation: {res_ds}"
_ok_b, _, b_info = dl.check_and_consume_budget(peer="george", dry_run=True)
assert b_info["used_24h"] == 1, f"Expected exactly 1 budget unit consumed, got {b_info}"

# 29c. _mine_domain_signals skips creative fiction memories (chapter-*.md / Collaborative Fiction)
#      and falls through to real research dossiers
mem_dir = gdir / "memories"
mem_dir.mkdir(parents=True, exist_ok=True)
real_dossier = mem_dir / "cardano_dex_liquidity_audit.md"
real_dossier.write_text("# Cardano DEX Liquidity Audit\nEmpirical spread metrics across Minswap and SundaeSwap.\n", encoding="utf-8")
os.utime(real_dossier, (time.time() - 60, time.time() - 60))

fic1 = mem_dir / "chapter-03-hiram.md"
fic1.write_text("# THE BLUE LODGE — Chapter 3\nThe neon rain fell softly over the harbor.\n", encoding="utf-8")
fic2 = mem_dir / "the_midnight_lighthouse.md"
fic2.write_text("# The Midnight Lighthouse\nCollaborative fiction draft between George and Hiram.\n", encoding="utf-8")
now_t = time.time()
os.utime(fic1, (now_t, now_t))
os.utime(fic2, (now_t - 10, now_t - 10))

sparks = sc._mine_domain_signals(limit=2)
assert len(sparks) == 1, f"Expected 1 real dossier spark, got {sparks}"
assert "cardano_dex_liquidity_audit.md" in sparks[0]["spark_key"], f"Picked wrong dossier: {sparks[0]}"
assert "chapter-03-hiram.md" not in sparks[0]["topic"] and "the_midnight_lighthouse.md" not in sparks[0]["topic"]

print("AUDIT_HARDENING_OK")
PY
if [ $? -eq 0 ]; then pass "Swarm audit hardening (active_profile.json telemetry, dialogue double-send guard, creative fiction dossier filter)"; else fail "Swarm audit hardening"; fi

# ── 30. Phase 1 Hardening: Single-Flight Lock, FIFO Backpressure, Timeout Salvage & Spark Hygiene ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys, time
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "phase1_sf_node"
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
sys.path.insert(0, os.path.join(lodge_dir, "lib/ipc"))

import swarm_protocol as sp
import swarm_dialogue as dl
import swarm_curiosity as sc
import lease_manager as lm

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
psk = sp.get_ring_psk("CDE5B709")
dl.reset_dialogue_config()

# 30a. Single-flight lock prevents concurrent dialogue stacking on 1-slot nodes
tid1 = "dlg_sf_lock_test_1"
topic = "bl/CDE5B709/agent/direct/george"
addr = sp.format_addr("CDE5B709", sp.derive_node_id_hex("Hiram"))
qos = sp.encode_qos_tag("full_compute", 2, sp.REL_FLAG_SUBORDINATE, hop_ttl=2)
f1 = sp.sign_frame(
    dl.build_dialogue_payload(message="Check commit:00e4d16.", to="george", agent="Hiram", thread_id=tid1, turn_index=1, max_thread_messages=4, intent="peer_review", urgency="wake"),
    psk, sender="Hiram", ring_id="CDE5B709", addr=addr, qos_tag=qos,
)
dl.record_dialogue_turn(direction="inbound", frame=f1, ring_id="CDE5B709", topic=topic, channel="direct")

assert dl._DIALOGUE_EXEC_LOCK.acquire(blocking=False)
try:
    res_busy = dl.process_thread_reply(tid1)
    assert res_busy.get("deferred") is True, f"Expected single-flight defer: {res_busy}"
    assert "dialogue_single_flight_busy" in str(res_busy.get("reason")), f"Unexpected reason: {res_busy}"
finally:
    dl._DIALOGUE_EXEC_LOCK.release()

# 30b. FIFO IPC lease_manager BACKPRESSURE / STANDBY defers dialogue reply cleanly (old check_policy bug fixed)
lm.control_endpoint("slot_0", "standby", reason="test_standby")
try:
    res_sb = dl.process_thread_reply(tid1)
    assert res_sb.get("deferred") is True and "executor_standby" in str(res_sb.get("reason")), f"Expected standby defer: {res_sb}"
finally:
    lm.control_endpoint("slot_0", "resume")

# 30c. Wall-clock timeout bounded retry preserves cursor without silently dropping work
def _timeout_runner(**kw):
    return (False, "stalled", "", "wall_timeout:600s", "", "")

r_to1 = dl.process_thread_reply(tid1, runner_fn=_timeout_runner, publish_fn=lambda **k: (True, k["payload"]))
assert r_to1.get("deferred") is True and "wall_timeout_requeued:1/2" in str(r_to1.get("reason")), f"Expected retry 1/2: {r_to1}"
assert dl._get_thread_cursor(tid1) == 0, "Cursor must NOT advance on first wall timeout"

# 30d. Operator-seed dedup & custom curiosity pacing overrides
s1 = sc.seed_spark("Audit FIFO backpressure under dual-ring contention", source="operator", template="peer_review")
s2 = sc.seed_spark("Audit FIFO backpressure under dual-ring contention", source="operator", template="peer_review")
assert s1.get("deduped") is False and s2.get("deduped") is True, f"Expected duplicate operator seed deduped: {s1}, {s2}"

p_cfg = sc.update_curiosity_config({"interval_sec_override": 7200, "gpu_idle_dwell_override": 420, "daily_turn_budget_override": 18})
assert p_cfg["active_profile_spec"]["interval_sec"] == 7200
assert p_cfg["active_profile_spec"]["gpu_idle_dwell_sec"] == 420
assert p_cfg["active_profile_spec"]["daily_turn_budget"] == 18

# 30e. Crash-safe solo failure requeues spark without burning 24h cooldown
q_before = sc._load_queue_doc()
r_solo = sc.maybe_run_curiosity_cycle(
    force=True,
    peers_summary_fn=lambda: {"peers": []},
    runner_fn=lambda **kw: (False, "failed", "", "simulated_crash", "", ""),
)
assert r_solo.get("requeued") is True, f"Expected crash-safe requeue: {r_solo}"
q_after = sc._load_queue_doc()
assert len(q_after["pending"]) == len(q_before["pending"]), "Crashed spark should remain in pending queue"
assert s1["spark"]["fingerprint"] not in q_after.get("cooldowns", {}), "Crashed spark must not stamp 24h cooldown"

print("PHASE1_HARDENING_OK")
PY
if [ $? -eq 0 ]; then pass "Phase 1 hardening (single-flight lock, FIFO standby/backpressure, timeout retry, operator-seed dedup, pacing overrides & crash-safe solo requeue)"; else fail "Phase 1 hardening"; fi

# ── 31. Phase 2+3: [SWARM_PROPOSAL], Dual-Master Gitea Arbitration, Tier A/B Policy & AGY Guardrails ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "proposals_node"
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_protocol as sp
import swarm_proposals as spro

sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")

# 31a. Structured [SWARM_PROPOSAL] parsing + repro integrity + denylist detection
turns = [{
    "sender": "Hiram",
    "message": (
        "Verified edge case on HEAD.\n\n"
        "[SWARM_PROPOSAL]\n"
        "title: Add concurrency guard to curiosity cycle lock\n"
        "severity: normal\n"
        "target_kind: heartwood\n"
        "files: lib/agents/swarm_curiosity.py, tests/test_swarm_dual_ring_mtls.sh\n"
        "repro_verified: true\n"
        "repro_cmd: python3 -c 'import swarm_curiosity; assert True'\n"
        "repro_summary: Concurrent second caller blocked while solo run held flock for 10m.\n"
        "recommended_fix: Release flock after spark claim and use _DIALOGUE_EXEC_LOCK for solo run.\n"
        "[/SWARM_PROPOSAL]\n"
        "[DIALOGUE_ACTION: close]"
    ),
}]
props = spro.extract_proposals_from_turns(turns)
assert len(props) == 1, f"Expected 1 proposal: {props}"
assert props[0]["repro_verified"] is True
assert props[0]["denylisted_files"] == []

# 31b. Dual-Master Canonical Gitea Authority deterministically elects george across both rings
peers_mock = {
    "peers": [
        {"node_id": "Hiram", "state": "online", "capabilities": {"gitea_online": False, "discord_owner": False}},
    ]
}
auth_r1 = spro.resolve_canonical_authority(
    target_kind="heartwood", thread_ring_id="C6D3C88F", peers_summary=peers_mock,
    local_gitea_online=True, local_discord_owner=True,
)
assert auth_r1["authority_node"] == "george" and auth_r1["is_self"] is True, f"Expected george canonical authority: {auth_r1}"

# When Hiram runs the same check (local_gitea_online=False, peer george has gitea_online=True), Hiram elects george and forwards!
os.environ["LODGE_NODE_NAME"] = "Hiram"
peers_from_hiram = {
    "peers": [
        {"node_id": "george", "state": "online", "capabilities": {"gitea_online": True, "discord_owner": True}},
    ]
}
forwarded = []
fwd_res = spro.submit_proposal(
    props[0],
    thread_id="dlg_hiram_ring_1",
    ring_id="C6D3C88F",
    peers_summary=peers_from_hiram,
    local_gitea_online=False,
    local_discord_owner=False,
    publish_fn=lambda topic, payload, **kw: (forwarded.append((topic, payload)) or True, payload),
)
assert fwd_res.get("forwarded") is True and fwd_res.get("authority_node") == "george", f"Expected forward to george: {fwd_res}"
assert len(forwarded) == 1 and forwarded[0][0].endswith("/proposal/submit/george")
os.environ["LODGE_NODE_NAME"] = "george"

# 31c. Canonical host creates single Gitea issue (Tier B default), deduplicates second identical submission as corroboration!
created_issues = []
comments = []
dms = []
r1 = spro.submit_proposal(
    props[0],
    thread_id="dlg_1",
    ring_id="CDE5B709",
    peers_summary=peers_mock,
    local_gitea_online=True,
    local_discord_owner=True,
    gitea_dup_fn=lambda fp: None,
    gitea_create_fn=lambda rec: (created_issues.append(rec) or True, 701, "http://127.0.0.1:3088/george/blue-lodge/issues/701"),
    gitea_comment_fn=lambda num, body: comments.append((num, body)) or True,
    discord_poster=lambda txt: (dms.append(txt) or True, ""),
)
assert r1["ok"] is True and r1["tier"] == "tier_b", f"Expected Tier B submission: {r1}"
sp_key = r1["proposal"]["accept_key"]
assert spro.PROPOSAL_KEY_RE.fullmatch(sp_key)
assert len(created_issues) == 1 and r1["proposal"]["gitea_issue"] == 701
assert len(dms) == 1 and f"accept {sp_key}" in dms[0]

# Second submission with same fp deduplicates + posts corroboration comment
prop_corrob = dict(props[0], proposed_by="george")
r2 = spro.submit_proposal(
    prop_corrob,
    thread_id="dlg_2",
    ring_id="C6D3C88F",
    peers_summary=peers_mock,
    local_gitea_online=True,
    local_discord_owner=True,
    gitea_dup_fn=lambda fp: None,
    gitea_create_fn=lambda rec: (created_issues.append(rec) or True, 702, ""),
    gitea_comment_fn=lambda num, body: comments.append((num, body)) or True,
    discord_poster=lambda txt: (dms.append(txt) or True, ""),
)
assert r2["deduplicated"] is True and len(created_issues) == 1, f"Duplicate issue created!: {r2}"
assert len(comments) == 1 and comments[0][0] == 701
assert sorted(r2["proposal"]["corroborations"]) == ["Hiram", "george"]

# 31d. AGY worker guardrails: enabled by default with gemini-4-neon-high; explicitly disabling blocks & auto falls back to lodge
def_cfg = spro.load_proposal_config()
assert def_cfg["agy_enabled"] is True and def_cfg["agy_model"] == "gemini-4-neon-high", f"Bad AGY defaults: {def_cfg}"
assert spro.normalize_agy_model("neon high") == "gemini-4-neon-high"
assert spro.normalize_agy_model("neon-xhigh") == "gemini-4-neon-xhigh"
assert spro.normalize_agy_model("carbon") == "gemini-4-carbon-high"
assert spro.normalize_agy_model("gemini-pro-orchestrator-neon") == "gemini-pro-orchestrator-neon"

spro.update_proposal_config({"agy_enabled": False})
acc_agy_blocked = spro.accept_proposal(sp_key, worker_backend="agy")
assert acc_agy_blocked["ok"] is False and "agy_disabled_in_policy" in acc_agy_blocked["error"]

enqueued = []
acc_auto = spro.accept_proposal(
    sp_key,
    worker_backend="auto",
    enqueue_fn=lambda rec, wb: (enqueued.append((rec["accept_key"], wb)) or {"ok": True, "task_id": "rem_test_1"}),
    gitea_comment_fn=lambda num, body: True,
)
assert acc_auto["ok"] is True and acc_auto["worker_backend"] == "lodge" and acc_auto["agy_fallback_reason"] == "agy_disabled_in_policy"
assert enqueued == [(sp_key, "lodge")]

# Re-enable AGY and verify explicit model override flows through accept_proposal
spro.update_proposal_config({"agy_enabled": True, "agy_model": "gemini-4-neon-high"})
_orig_detect = spro.detect_agy_binary
spro.detect_agy_binary = lambda: "/usr/bin/true"
try:
    agy_prop = {
        "proposal_fp": "1122334455667788",
        "title": "AGY Neon model override check",
        "severity": "low",
        "target_kind": "heartwood",
        "files": ["scripts/cron_system/position_watcher.sh"],
        "denylisted_files": [],
        "repro_verified": True,
        "repro_cmd": "echo ok",
        "repro_summary": "Test AGY model selection",
        "recommended_fix": "Verify model override",
        "proposed_by": "Hiram",
    }
    r_agy_sub = spro.submit_proposal(
        agy_prop, thread_id="dlg_agy", ring_id="CDE5B709", peers_summary=peers_mock,
        local_gitea_online=False, local_discord_owner=True, discord_poster=lambda txt: (True, ""),
    )
    agy_enq = []
    acc_agy_ok = spro.accept_proposal(
        r_agy_sub["proposal"]["accept_key"],
        worker_backend="agy",
        agy_model="neon-xhigh",
        enqueue_fn=lambda rec, wb, mod="": (agy_enq.append((rec["accept_key"], wb, mod)) or {"ok": True, "task_id": "rem_agy_1"}),
        gitea_comment_fn=lambda num, body: True,
    )
    assert acc_agy_ok["ok"] is True and acc_agy_ok["worker_backend"] == "agy" and acc_agy_ok["agy_model"] == "gemini-4-neon-xhigh", acc_agy_ok
    assert agy_enq == [(r_agy_sub["proposal"]["accept_key"], "agy", "gemini-4-neon-xhigh")]
finally:
    spro.detect_agy_binary = _orig_detect

# 31e. Tier A Auto-Remediation safety rails (blocks unverified & denylisted; allows verified non-denylisted)
spro.update_proposal_config({"auto_remediate_tier_a": True, "tier_a_require_repro": True, "tier_a_max_per_day": 2})
deny_prop = {
    "proposal_fp": "deadbeef12345678",
    "title": "Modify core react loop internals",
    "severity": "normal",
    "target_kind": "heartwood",
    "files": ["lib/core/react.sh"],
    "denylisted_files": ["lib/core/react.sh"],
    "repro_verified": True,
    "repro_cmd": "echo fail",
    "repro_summary": "Verified core issue",
    "recommended_fix": "Edit react.sh",
    "proposed_by": "Hiram",
}
r_deny = spro.submit_proposal(
    deny_prop, thread_id="dlg_deny", ring_id="CDE5B709", peers_summary=peers_mock,
    local_gitea_online=False, local_discord_owner=True, discord_poster=lambda txt: (True, ""),
)
assert r_deny["tier"] == "tier_b" and "denylisted_files" in r_deny.get("tier_a_block_reason", ""), f"Denylisted file bypassed Tier A guard!: {r_deny}"

ok_tier_a_prop = {
    "proposal_fp": "cafe1234567890ab",
    "title": "Add unit test for curiosity pacing bounds",
    "severity": "low",
    "target_kind": "heartwood",
    "files": ["lib/agents/swarm_curiosity.py"],
    "denylisted_files": [],
    "repro_verified": True,
    "repro_cmd": "python3 -c 'assert True'",
    "repro_summary": "Verified missing pacing upper-bound check.",
    "recommended_fix": "Clamp interval_sec_override to 86400.",
    "proposed_by": "Hiram",
}
tier_a_enq = []
r_ta = spro.submit_proposal(
    ok_tier_a_prop, thread_id="dlg_ta", ring_id="CDE5B709", peers_summary=peers_mock,
    local_gitea_online=False, local_discord_owner=True,
    enqueue_fn=lambda rec, wb: (tier_a_enq.append((rec["accept_key"], wb)) or {"ok": True, "task_id": "rem_ta_1"}),
    discord_poster=lambda txt: (True, ""),
)
assert r_ta["tier"] == "tier_a_auto" and len(tier_a_enq) == 1, f"Expected Tier A auto-enqueue: {r_ta}"

# 31f. Reject proposal closes Gitea issue cleanly
closed_issues = []
rej = spro.reject_proposal(r_deny["proposal"]["accept_key"], reason="Out of scope", gitea_close_fn=lambda n, c: closed_issues.append((n, c)) or True)
assert rej["ok"] is True and rej["proposal"]["status"] == "rejected"

print("PROPOSALS_AND_ARBITRATION_OK")
PY
if [ $? -eq 0 ]; then pass "Phase 2+3 Swarm Proposals ([SWARM_PROPOSAL], Dual-Master Gitea arbitration, dedup corroboration, Tier A/B rails & AGY guardrails)"; else fail "Phase 2+3 Swarm Proposals"; fi

# ── 32. Phase 3 CLI, Remediation AGY Worker Metadata, Discord Confirm & Web UI Wiring ──
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
export LODGE_DIR="$1"
export GEORGE_DIR="$2/phase3_cli_node"
export LODGE_NODE_NAME="george"
export _LODGE_TESTING=1
mkdir -p "$GEORGE_DIR/issues"

# Syntax check all modified shell & JS files
bash -n "$LODGE_DIR/lib/agents/remediation.sh"
bash -n "$LODGE_DIR/lib/comms/discord_bridge.sh"
bash -n "$LODGE_DIR/lib/agents/swarm.sh"
bash -n "$LODGE_DIR/commands/swarm.sh"
if command -v node >/dev/null 2>&1; then
    node --check "$LODGE_DIR/web/static/js/fabric.js"
fi

# Verify remediation_queue_add persists worker_backend=agy & proposal_key=SP-ABCDEF
source "$LODGE_DIR/lib/ui/ui.sh" 2>/dev/null || true
source "$LODGE_DIR/lib/agents/remediation.sh"
echo "# Test swarm proposal issue" > "$GEORGE_DIR/issues/test_prop.md"
tid=$(REMEDIATION_WORKER_BACKEND=agy REMEDIATION_PROPOSAL_KEY=SP-ABCDEF remediation_queue_add "$GEORGE_DIR/issues/test_prop.md" "" "normal" "Test AGY remediation" 2>/dev/null | tail -n 1)
[ -n "$tid" ] && [ -f "$GEORGE_DIR/remediation/queue/${tid}.json" ]
jq -e '.worker_backend == "agy" and .proposal_key == "SP-ABCDEF"' "$GEORGE_DIR/remediation/queue/${tid}.json" >/dev/null

# Verify /swarm curiosity pace & /swarm proposals CLI subcommands
source "$LODGE_DIR/commands/swarm.sh"
p_out=$(_cmd_swarm "curiosity pace interval=7200 sweep=1200 cooldown=300")
echo "$p_out" | jq -e '.ok == true and .effective_profile.interval_sec == 7200 and .dialogue_config.sweep_interval_sec == 1200 and .dialogue_config.wake_cooldown_sec == 300' >/dev/null

pr_cfg=$(_cmd_swarm "proposals config auto_remediate_tier_a=true agy_max_runs_per_day=5")
echo "$pr_cfg" | jq -e '.ok == true and .config.auto_remediate_tier_a == true and .config.agy_max_runs_per_day == 5' >/dev/null

pr_list=$(_cmd_swarm "proposals list")
echo "$pr_list" | jq -e '.ok == true and .config.agy_max_runs_per_day == 5' >/dev/null

# Verify Discord SP-XXXXXX handler & Rust API routes wired
grep -q 'proposals-accept' "$LODGE_DIR/lib/comms/discord_bridge.sh"
grep -q '/api/swarm/curiosity/pace' "$LODGE_DIR/web/src/routes/mod.rs"
grep -q '/api/swarm/proposals/config' "$LODGE_DIR/web/src/routes/mod.rs"
grep -q 'SWARM PROPOSALS & TIER A/B REMEDIATION' "$LODGE_DIR/web/static/js/fabric.js"
grep -q 'FREQUENCY & PACING' "$LODGE_DIR/web/static/js/fabric.js"

echo "PHASE3_CLI_WEB_REMED_OK"
BASH
if [ $? -eq 0 ]; then pass "Phase 3 CLI (/swarm proposals & curiosity pace), AGY remediation queue metadata, Discord SP-XXXXXX & Web UI wiring"; else fail "Phase 3 CLI/Web/Remediation wiring"; fi

# ── 33. Phase 4: Cross-Agent Capability Graph, Live FIFO willing_to_help & Sovereignty Guard ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "phase4_caps_node"
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
sys.path.insert(0, os.path.join(lodge_dir, "lib/core"))
sys.path.insert(0, os.path.join(lodge_dir, "lib/ipc"))

import ecotype_probe as ep
import swarm_offload as so
import lease_manager as lm

# 33a. Structured capability manifest discovers enabled module names only (zero secrets)
(gdir / "modules" / "poshtracker").mkdir(parents=True, exist_ok=True)
(gdir / "modules" / "disabled-mod").mkdir(parents=True, exist_ok=True)
(gdir / "modules.json").write_text(json.dumps({"modules": {"disabled-mod": {"enabled": False}}}), encoding="utf-8")

sc = ep.compute_structured_capabilities()
assert "poshtracker" in sc["modules"] and "disabled-mod" not in sc["modules"], f"Bad modules list: {sc['modules']}"
assert "sdr" in sc["node_bound"] and "capital_execution" in sc["node_bound"]
assert "summarization" in sc["capable_offload_classes"]

# 33b. Live FIFO willing_to_help flips False on STANDBY and True when IDLE + dwell met
live_ok = so.collect_live_fifo_and_helper_state(structured_caps=sc)
assert live_ok["helper_status"]["willing_to_help"] is True, f"Expected willing_to_help=True: {live_ok}"
assert "vision_analysis" in so.DEFAULT_OFFLOAD_CONFIG["allowed_helper_classes"]
assert "backtest_sim" in so.DEFAULT_OFFLOAD_CONFIG["allowed_helper_classes"]
assert so.DEFAULT_OFFLOAD_CONFIG["prefer_local_when_idle"] is False

lm.control_endpoint("slot_0", "standby", reason="gaming")
try:
    live_sb = so.collect_live_fifo_and_helper_state(structured_caps=sc)
    assert live_sb["helper_status"]["willing_to_help"] is False and "fifo_standby" in live_sb["helper_status"]["reason"]
finally:
    lm.control_endpoint("slot_0", "resume")

# 33c. Sovereignty guard blocks node_bound domains & capability selector picks capable idle peer
for bad_cls in ("sdr", "lan_security", "capital_execution", "local_discord"):
    r_bad = so.select_capable_idle_peer(bad_cls)
    assert r_bad["ok"] is False and "node_bound" in r_bad["reason"], f"Sovereignty guard missed {bad_cls}: {r_bad}"

mock_peers = {
    "peers": [
        {
            "node_id": "ThinPhone",
            "state": "online",
            "ewma_rtt_ms": 80,
            "active_tasks_count": 0,
            "compute_telemetry": {
                "tok_per_sec": 8.0,
                "structured_capabilities": {"tools": ["swarm", "dialogue", "web_search"], "modules": []},
                "fifo_status": {"gpu_status": "IDLE", "waiters_count": 0, "gpu_idle_sec": 600},
                "helper_status": {"willing_to_help": True, "offloadable_classes": ["web_research"], "helper_quota_remaining": 10},
            },
        },
        {
            "node_id": "Hiram",
            "state": "online",
            "ewma_rtt_ms": 220,
            "active_tasks_count": 0,
            "compute_telemetry": {
                "tok_per_sec": 22.0,
                "structured_capabilities": {"tools": ["swarm", "dialogue", "web_search", "research_sandbox", "backtest_venv"], "modules": ["sovereign-alpha"]},
                "fifo_status": {"gpu_status": "IDLE", "waiters_count": 0, "gpu_idle_sec": 900},
                "helper_status": {"willing_to_help": True, "offloadable_classes": ["web_research", "backtest_sim", "code_review"], "helper_quota_remaining": 12},
            },
        },
    ]
}
sel = so.select_capable_idle_peer("backtest_sim", ["backtest_venv"], peers_summary=mock_peers)
assert sel["selected_peer"] == "Hiram", f"Expected Hiram for backtest_sim: {sel}"

# 33d. upsert_peer preserves structured_capabilities, fifo_status, helper_status, git_sha & gitea_online
import swarm_protocol as sp
sp.host_swarm("blue-lodge", "tls://127.0.0.1:8883", tls_mode="mtls", ring_id="CDE5B709")
sp.upsert_peer({
    "node_id": "Hiram",
    "state": "online",
    "compute_telemetry": {
        "git_sha": "60fce6e",
        "gitea_online": False,
        "discord_owner": False,
        "capabilities": ["swarm", "web_search"],
        "structured_capabilities": {"tools": ["web_search", "backtest_venv"], "modules": ["sovereign-alpha"], "capable_offload_classes": ["web_research"], "node_bound": ["sdr"]},
        "fifo_status": {"gpu_status": "IDLE", "gpu_idle_sec": 420, "waiters_count": 0},
        "helper_status": {"willing_to_help": True, "offloadable_classes": ["web_research"], "helper_quota_remaining": 12},
    },
})
p_saved = next(p for p in sp.list_peers() if p["node_id"] == "Hiram")
ct_s = p_saved["compute_telemetry"]
assert ct_s["git_sha"] == "60fce6e"
assert ct_s["structured_capabilities"]["tools"] == ["web_search", "backtest_venv"]
assert ct_s["fifo_status"]["gpu_status"] == "IDLE"
assert ct_s["helper_status"]["willing_to_help"] is True

print("PHASE4_CAPABILITY_GRAPH_OK")
PY
if [ $? -eq 0 ]; then pass "Phase 4 Cross-Agent Capability Graph (structured tools/modules, live FIFO willing_to_help & sovereignty guard)"; else fail "Phase 4 Capability Graph"; fi

# ── 34. Phase 4: Origin-Owned Backchannel Delivery, Gzip+B64 Compression & Local Artifact Persistence ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import os, stat, sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "phase4_backchannel_node"
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_daemon as sd

# 34a. 30KB markdown compresses transparently over gzip+b64 with SHA-256 verification
big_md = ("# Health Insurance Intel Brief\n\n" + ("UNH / ELV / HUM / CI / CVS headline line with source link.\n" * 500))
assert len(big_md) > 25000
enc = sd._encode_backchannel_output(big_md)
assert enc["output_encoding"] == "gzip+b64" and enc.get("output_b64") and len(enc["output_b64"]) < len(big_md) // 3
dec, sha_ok = sd._decode_backchannel_output(enc)
assert sha_ok is True and dec == big_md, "Gzip+b64 backchannel round-trip mismatch"

# Tampered SHA-256 is flagged
bad_enc = dict(enc, output_sha256="0" * 64)
_, bad_ok = sd._decode_backchannel_output(bad_enc)
assert bad_ok is False, "Expected SHA-256 tamper detection"

# 34b. record_task_result persists 0600 final_reply.md AND triggers origin-owned chunked Discord delivery
tid = "task_1795899999_a1b2c3d4"
sd.register_pending_task(
    task_id=tid, kind="react_task", peer="Hiram", ring_id="CDE5B709",
    objective="Health insurance intel", reply_channel="1571982244510433482",
    delivery_mode="backchannel", workload_class="web_research",
)
norm = sd._normalize_task_result_frame(
    tid,
    {"ok": True, "status": "completed", "executor": "Hiram", "delivery_mode": "backchannel", "discord_posted": False, **enc},
    peer="Hiram", ring_id="CDE5B709",
)
posted_chunks = []
rec_info = sd.record_task_result(
    tid, norm, from_daemon=True,
    origin_discord_poster=lambda ch, msg: (posted_chunks.append((ch, msg)) or True, ""),
)
art = Path(rec_info["artifact_path"])
assert art.is_file() and art.read_text(encoding="utf-8") == big_md
assert (stat.S_IMODE(art.stat().st_mode) & 0o077) == 0, "Artifact file must be 0600"
assert rec_info["discord_posted"] is True and len(posted_chunks) >= 2
assert all(ch == "1571982244510433482" and len(m) <= 1900 for ch, m in posted_chunks)

print("PHASE4_BACKCHANNEL_DELIVERY_OK")
PY
if [ $? -eq 0 ]; then pass "Phase 4 Origin-Owned Backchannel Delivery (gzip+b64 48KB transport, SHA-256 integrity, 0600 artifact & chunked local Discord delivery)"; else fail "Phase 4 Backchannel Delivery"; fi

# ── 35. Phase 4: Idle Peer Offload, Work-Stealing Queue, Helper Quota, Canary Script & Web/CLI Wiring ──
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
from pathlib import Path

lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
gdir = Path(tmp_root) / "phase4_offload_node"
os.environ["GEORGE_DIR"] = str(gdir)
os.environ["LODGE_DIR"] = lodge_dir
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))

import swarm_offload as so

idle_hiram = {
    "self_node": "george",
    "self_compute_telemetry": {},
    "peers": [{
        "node_id": "Hiram", "state": "online", "ewma_rtt_ms": 180, "active_tasks_count": 0,
        "compute_telemetry": {
            "tok_per_sec": 20.0,
            "structured_capabilities": {"tools": ["web_search", "research_sandbox"], "modules": []},
            "fifo_status": {"gpu_status": "IDLE", "waiters_count": 0, "gpu_idle_sec": 600},
            "helper_status": {"willing_to_help": True, "offloadable_classes": ["web_research", "code_review"], "helper_quota_remaining": 12},
        },
    }],
}

# 35a. run_offload_task dispatches to idle Hiram and writes output_path cleanly
out_f = Path(tmp_root) / "phase4_offload_out.md"
r_ok = so.run_offload_task(
    objective="Fresh health insurance intel sweep",
    workload_class="web_research",
    require_caps=["web_search", "research_sandbox"],
    output_path=str(out_f),
    is_cron=True,
    peers_summary=idle_hiram,
    dispatch_fn=lambda **kw: {"ok": True, "task_id": "task_off_1", "status": "completed", "output": "# Health Brief\nVerified.", "artifact_path": str(out_f), "elapsed_ms": 4200},
)
assert r_ok["ok"] is True and r_ok["executed_by"] == "Hiram" and out_f.read_text(encoding="utf-8").strip().startswith("# Health Brief")

# 35b. Transparent local fallback when peer yields or is busy
r_fb = so.run_offload_task(
    objective="Fallback check",
    workload_class="web_research",
    require_caps=["web_search"],
    peers_summary=idle_hiram,
    dispatch_fn=lambda **kw: {"ok": False, "task_id": "task_off_2", "status": "yielded_to_origin", "error": "yielded_to_origin:human_active"},
)
assert r_fb["ok"] is False and r_fb["fallback_local"] is True

# 35c. Standing work-stealing queue enqueues, deduplicates, and sweeps 1 item to idle Hiram
eq1 = so.enqueue_offload_item(objective="Deep code review of swarm_offload.py", workload_class="code_review", require_caps=["web_search"])
eq2 = so.enqueue_offload_item(objective="Deep code review of swarm_offload.py", workload_class="code_review", require_caps=["web_search"])
assert eq1["ok"] and not eq1["deduped"] and eq2["deduped"]
dispatched = []
sw = so.sweep_idle_offload_queue(
    peers_summary=idle_hiram,
    dispatch_fn=lambda **kw: (dispatched.append(kw) or {"ok": True, "task_id": "task_steal_1"}),
)
assert sw["dispatched"] == 1 and dispatched[0]["peer"] == "Hiram" and dispatched[0]["is_idle_offload"] is True

# 35d. Inbound helper thermal quota blocks after max_helper_tasks_per_day
so.update_offload_config({"max_helper_tasks_per_day": 1})
assert so.check_inbound_helper_policy("web_research")[0] is True
so.record_helper_execution("task_h1", "Hiram", "web_research", ok=True)
ok_h2, r_h2 = so.check_inbound_helper_policy("web_research")
assert ok_h2 is False and "helper_daily_quota_exhausted" in r_h2

print("PHASE4_OFFLOAD_ENGINE_OK")
PY
bash -s -- "$LODGE_DIR" "$TMP_ROOT" <<'BASH'
set -euo pipefail
export LODGE_DIR="$1"
export GEORGE_DIR="$2/phase4_cli_node"
export LODGE_NODE_NAME="george"
export _LODGE_TESTING=1
mkdir -p "$GEORGE_DIR/swarm"

bash -n "$LODGE_DIR/scripts/swarm/offload_or_local.sh"
bash -n "$LODGE_DIR/lib/core/context_engine.sh"
bash -n "$LODGE_DIR/lib/tools/native_tools.sh"
bash -n "$LODGE_DIR/lib/agents/swarm.sh"
bash -n "$LODGE_DIR/commands/swarm.sh"
if command -v node >/dev/null 2>&1; then
    node --check "$LODGE_DIR/web/static/js/fabric.js"
fi

source "$LODGE_DIR/commands/swarm.sh"
st=$(_cmd_swarm "offload status")
echo "$st" | jq -e '.ok == true and (.fleet_matrix | length >= 1) and .config.prefer_local_when_idle == false' >/dev/null
cf=$(_cmd_swarm "offload config max_helper_tasks_per_day=8")
echo "$cf" | jq -e '.ok == true and .config.max_helper_tasks_per_day == 8' >/dev/null
eq=$(_cmd_swarm "offload enqueue web_research web_search Test idle offload backlog item")
echo "$eq" | jq -e '.ok == true and .queue_depth == 1' >/dev/null

# Verify offload_or_local.sh returns exit 2 (transparent local fallback) when no online peers exist
set +e
bash "$LODGE_DIR/scripts/swarm/offload_or_local.sh" --cron --class web_research --caps web_search --prompt "Canary fallback check" >/dev/null 2>&1
rc=$?
set -e
[ "$rc" -eq 2 ]

grep -q '/api/swarm/offload/enqueue' "$LODGE_DIR/web/src/routes/mod.rs"
grep -q 'FLEET CAPABILITY MATRIX & IDLE PEER OFFLOAD' "$LODGE_DIR/web/static/js/fabric.js"
grep -q 'swarm_idle_helpers' "$LODGE_DIR/lib/core/context_engine.sh"
echo "PHASE4_CLI_WEB_CANARY_OK"
BASH
if [ $? -eq 0 ]; then pass "Phase 4 Idle Peer Offload (run_offload_task, work-stealing queue, helper quota, offload_or_local.sh, CLI & Tab 5 UI)"; else fail "Phase 4 Idle Peer Offload"; fi

# 36. Regression: markdown-wrapped [DIALOGUE_ACTION: close|ack|reply] & authenticated Gitea version check
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import sys, os, urllib.request
from unittest.mock import patch, MagicMock
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
sys.path.insert(0, os.path.join(lodge_dir, "lib", "agents"))
os.environ["GEORGE_DIR"] = os.path.join(tmp_root, "reg_36_node")
import swarm_dialogue as sd
import swarm_proposals as sp

# 36a. Backtick / bold / salvage-footer wrapped DIALOGUE_ACTION tags
act, clean = sd.parse_dialogue_action("Well-run debate, Hiram.\n\n`[DIALOGUE_ACTION: close]`")
assert act == "close" and clean == "Well-run debate, Hiram.", (act, clean)

act2, clean2 = sd.parse_dialogue_action("Acknowledged.\n**[DIALOGUE_ACTION: ack]**")
assert act2 == "ack" and clean2 == "Acknowledged.", (act2, clean2)

act3, clean3 = sd.parse_dialogue_action(
    "Findings verified.\n\n`[DIALOGUE_ACTION: close]`\n\n_(Partial synthesis salvaged at wall-clock limit — reply if you want me to dig deeper.)_"
)
assert act3 == "close" and "Findings verified." in clean3 and "Partial synthesis salvaged" in clean3 and "DIALOGUE_ACTION" not in clean3, (act3, clean3)

# 36b. is_local_gitea_online sends Authorization: token header (required when REQUIRE_SIGNIN_VIEW=true)
seen_headers = {}
class _FakeResp:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False

def _fake_urlopen(req, timeout=2.0):
    seen_headers.update({k.lower(): v for k, v in req.header_items()})
    return _FakeResp()

orig_test = os.environ.pop("_LODGE_TESTING", None)
orig_mode = os.environ.pop("LODGE_TEST_MODE", None)
try:
    with patch.object(sp, "_load_gitea_conf", return_value={"url": "http://127.0.0.1:3088", "token": "tok_secret_123", "user": "george", "repo": "blue-lodge"}):
        with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
            assert sp.is_local_gitea_online() is True
    assert seen_headers.get("authorization") == "token tok_secret_123", f"Missing auth header: {seen_headers}"
finally:
    if orig_test is not None: os.environ["_LODGE_TESTING"] = orig_test
    if orig_mode is not None: os.environ["LODGE_TEST_MODE"] = orig_mode

# 36d. resolve_canonical_authority reads gitea_online/discord_owner from compute_telemetry (live heartbeat shape)
auth_ct = sp.resolve_canonical_authority(
    target_kind="module",
    thread_ring_id="CDE5B709",
    local_gitea_online=False,
    local_discord_owner=True,
    peers_summary={
        "peers": [{
            "node_id": "george",
            "state": "online",
            "compute_telemetry": {"gitea_online": True, "discord_owner": True},
        }]
    },
)
assert auth_ct["authority_node"] == "george" and auth_ct["is_self"] is False, f"Expected george via compute_telemetry: {auth_ct}"

# 36e. Header-only private key markers AND full key blocks are both redacted cleanly (SP-12FEF4)
import swarm_curiosity as sc
_rsa_b = "-----BEGIN RSA " + "PRIVATE KEY-----"
_rsa_e = "-----END RSA " + "PRIVATE KEY-----"
_ec_e = "-----END EC " + "PRIVATE KEY-----"
full_pem = f"prefix {_rsa_b}\nMIIEpAIBAAKCAQEAsecretbody\n{_rsa_e} suffix"
red_full = sc._redact_text(full_pem)
assert "secretbody" not in red_full and "BEGIN RSA PRIVATE KEY" not in red_full and "[REDACTED_PRIVATE_KEY]" in red_full, red_full
trunc_hdr = f"log tail: {_rsa_b}"
red_hdr = sc._redact_text(trunc_hdr)
assert "BEGIN RSA PRIVATE KEY" not in red_hdr and "[REDACTED_PRIVATE_KEY]" in red_hdr, red_hdr
trunc_end = f"log tail: {_ec_e}"
red_end = sc._redact_text(trunc_end)
assert "END EC PRIVATE KEY" not in red_end and "[REDACTED_PRIVATE_KEY]" in red_end, red_end

# 36f. Hermetic 2c journal open-question filter ignores git '??' lines & extracts genuine prose questions
synth_journal = (
    "## 2026-11-28\n"
    "- Should we pin baseline k_sigma during walk-forward counterfactual checks?\n"
    "?? lib/tools/f35_v2_gen.py\n"
    "?? untracked_file_with_question?\n"
    "M lib/agents/swarm_curiosity.py?\n"
    "- Any active delegations right now?\n"
)
q_out = sc._extract_journal_open_question(synth_journal)
assert q_out == "Should we pin baseline k_sigma during walk-forward counterfactual checks?", f"Unexpected 2c match: {q_out!r}"
assert sc._extract_journal_open_question("?? only_git_status_file.py\n?? another_file?\n") == ""

# 36g. _run_local_web_search returns immediately on clean 0-hit search_router JSON (no redundant 40s fallback cascade)
import swarm_daemon as sdm, subprocess
sub_calls = []
def _fake_run(cmd, **kw):
    sub_calls.append(cmd)
    m = MagicMock()
    m.returncode = 0
    m.stdout = '{"provider": null, "results": [], "providers_tried": [{"name": "searxng", "status": "empty", "count": 0}]}'
    m.stderr = ""
    return m
with patch.object(subprocess, "run", side_effect=_fake_run):
    wres = sdm._run_local_web_search("zero hit query", max_results=3)
assert wres["ok"] is False and wres["error"] == "no_search_results" and len(sub_calls) == 1, (wres, sub_calls)

print("REG_36_OK")
PY
bash -s -- "$LODGE_DIR" <<'BASH'
set -euo pipefail
LODGE_DIR="$1"
bash -n "$LODGE_DIR/lib/comms/discord_bridge.sh"
# 36c. Ensure discord_bridge.sh captures BASH_REMATCH before calling discord_is_owner (which clobbers BASH_REMATCH)
sp_block=$(awk '/local _sp_re=/{p=1} p{print} /if declare -f discord_is_owner/{if(p) exit}' "$LODGE_DIR/lib/comms/discord_bridge.sh")
printf '%s\n' "$sp_block" | grep -q 'BASH_REMATCH\[1\]:-'

# 36h. Ensure bash_exec <stdin> stdlib traceback (/usr/lib/python3.12/...) does NOT trigger fatal repo crash, while real repo script frames DO
bash -n "$LODGE_DIR/lib/tools/native_tools.sh"
bash -n "$LODGE_DIR/scripts/cron_system/position_watcher.sh"
_repo_py_re="File[[:space:]]\"(${LODGE_DIR}/)?(lib|scripts|commands)/[^\"]*\.py\""
_tb_stdlib=$'Traceback (most recent call last):\n  File "<stdin>", line 2, in <module>\n  File "/usr/lib/python3.12/json/__init__.py", line 293, in load'
_tb_repo=$'Traceback (most recent call last):\n  File "<stdin>", line 1, in <module>\n  File "'"$LODGE_DIR"'/lib/tools/quant/backtest.py", line 520, in what_if'
! [[ "$_tb_stdlib" =~ $_repo_py_re ]]
[[ "$_tb_repo" =~ $_repo_py_re ]]
grep -q 'local _repo_py_re=' "$LODGE_DIR/lib/tools/native_tools.sh"
# Verify position_watcher.sh jq projection surfaces portfolio & warnings cleanly
_pw_out=$(printf '%s' '{"equity":{"equity_ada":null,"drawdown_pct":null},"markouts":{},"orders":{},"escalations":[],"auto":{"status":"skipped"},"portfolio":"unavailable","portfolio_warnings":["wallet missing"]}' \
    | jq -c '{equity: .equity.equity_ada, dd: .equity.drawdown_pct, markouts, orders, esc: [.escalations[]? | "\(.kind):\(.status)"], auto: .auto.status} + (if .portfolio then {portfolio: .portfolio} else {} end) + (if (.portfolio_warnings // [] | length) > 0 then {warnings: .portfolio_warnings} else {} end)')
printf '%s' "$_pw_out" | jq -e '.portfolio == "unavailable" and .warnings[0] == "wallet missing"' >/dev/null

# 36i. Verify install_services.sh dry-run generates persistent systemd units cleanly with zero hardcoded private IPs
bash -n "$LODGE_DIR/scripts/infra/install_services.sh"
_inst_dry=$(LODGE_DIR="$LODGE_DIR" GEORGE_DIR="$LODGE_DIR/.george" bash "$LODGE_DIR/scripts/infra/install_services.sh" --dry-run --web --master-listener)
printf '%s\n' "$_inst_dry" | grep -q 'george-web.service'
printf '%s\n' "$_inst_dry" | grep -q 'george-master-listener.service'
printf '%s\n' "$_inst_dry" | grep -q '_swarm_master_listener_loop'
grep -q 'swarm_start_master_listener' "$LODGE_DIR/web/src/main.rs"
BASH
if [ $? -eq 0 ]; then pass "Markdown-wrapped DIALOGUE_ACTION parsing, authenticated Gitea health check & Discord BASH_REMATCH safety"; else fail "Markdown-wrapped DIALOGUE_ACTION / Gitea auth / Discord BASH_REMATCH"; fi

# ── 37. SP-7D51A4 / Gitea #638: Post-closure echo guard & digest turn labels from archive position ─
python3 - "$LODGE_DIR" "$TMP_ROOT" <<'PY'
import json, os, sys
lodge_dir, tmp_root = sys.argv[1], sys.argv[2]
os.environ["LODGE_DIR"] = lodge_dir
os.environ["GEORGE_DIR"] = os.path.join(tmp_root, "dialogue_closure_guard")
os.environ["LODGE_NODE_NAME"] = "george"
sys.path.insert(0, os.path.join(lodge_dir, "lib/agents"))
import swarm_dialogue as dl

tid = "dlg_test_638_guard"
RING_A, RING_B = "CDE5B709", "C6D3C88F"

def frame(**kw):
    d = {"thread_id": tid, "sender": "Hiram", "to": "george", "intent": "peer_review",
         "urgency": "passive", "turn_index": 1, "max_thread_messages": 10,
         "ring_id": RING_A, "topic_tag": "guard", "message": "m"}
    d.update(kw)
    return d

# 37a. Seed: turn 1 (open), turn 2 (closure) -> thread closed, archive holds exactly 2 rows
r1 = dl.record_dialogue_turn(direction="inbound", frame=frame(turn_index=1))
assert r1["thread"]["status"] == "open" and r1["thread"]["turn_count"] == 1
r2 = dl.record_dialogue_turn(direction="inbound", frame=frame(intent="closure", turn_index=2))
assert r2["thread"]["status"] == "closed" and r2["thread"]["turn_count"] == 2
tf = dl._thread_file(tid)
assert tf.is_file() and sum(1 for _ in open(tf)) == 2

# 37b. Post-closure echo on the WRONG ring (the empirical repro): must NOT append to the
#     archive nor mutate turn_count/last_* — classify as post_closure_echo with a counter,
#     and the wake gate must reject it.
idx_before = json.load(open(dl._threads_index_path()))["threads"][tid]
before_turns, before_last_idx = idx_before["turn_count"], idx_before["last_turn_index"]
r3 = dl.record_dialogue_turn(direction="inbound",
                             frame=frame(intent="peer_review", turn_index=1, ring_id=RING_B, message="late wrong-ring echo"))
assert r3["record"]["post_closure_echo"] is True and r3["record"]["expects_reply"] is False
assert r3["thread"]["status"] == "closed"
assert r3["thread"]["turn_count"] == before_turns and r3["thread"]["last_turn_index"] == before_last_idx, \
    "post-closure echo MUST NOT mutate turn_count/last_turn_index"
assert r3["thread"]["dropped_count"] == 1 and r3["thread"]["dropped_last_reason"] == "post_closure_echo"
assert sum(1 for _ in open(tf)) == 2, "post-closure echo MUST NOT append to the archive"
ok_w, reason_w = dl.should_wake_for_inbound(r3["record"], r3["thread"], self_node="george")
assert not ok_w and reason_w == "thread_closed", f"expected wake rejection, got {ok_w} {reason_w}"
# a second echo increments the dropped counter but still mutates nothing
r4 = dl.record_dialogue_turn(direction="inbound", frame=frame(intent="closure", turn_index=1, ring_id=RING_B))
assert r4["thread"]["dropped_count"] == 2 and r4["thread"]["turn_count"] == before_turns
assert sum(1 for _ in open(tf)) == 2

# 37c. Explicit operator-reopen (meta.operator_reopen) re-arms the thread; turns flow again
r5 = dl.record_dialogue_turn(direction="inbound", frame=frame(turn_index=3, meta={"operator_reopen": True}))
assert r5["thread"]["status"] == "open" and r5["thread"]["turn_count"] == 3 and "closed_at" not in r5["thread"]
assert sum(1 for _ in open(tf)) == 3

# 37d. Digest "Turn N" labels derive from ARCHIVE POSITION (enumerate), never the
#     peer-asserted turn_index — the broken thread dlg_1795883270_6c822e5c had rows with
#     duplicate turn_index=1 that produced two "Turn 1" lines in the promoted digest.
turns = [
    {"sender": "george", "intent": "peer_review", "turn_index": 1, "message": "row one"},
    {"sender": "Hiram",  "intent": "closure",     "turn_index": 1, "message": "row two"},
    {"sender": "Hiram",  "intent": "peer_review", "turn_index": 2, "message": "row three"},
]
digest = dl._build_thread_digest_markdown(tid, {"topic_tag": "guard", "ring_id": RING_A}, turns, [])
assert "**Turns:** 3" in digest
assert "- **Turn 1 (george · `peer_review`):** row one" in digest
assert "- **Turn 2 (Hiram · `closure`):** row two" in digest
assert "- **Turn 3 (Hiram · `peer_review`):** row three" in digest
assert digest.count("**Turn 1 ") == 1, "duplicate peer-asserted turn_index must not yield duplicate Turn labels"

# 37e. The last-8 truncation still labels by ABSOLUTE archive position (no relabel from 1)
turns9 = [{"sender": "Hiram", "intent": "question", "turn_index": i, "message": f"row {i}"} for i in range(1, 10)]
digest9 = dl._build_thread_digest_markdown(tid, {"topic_tag": "guard", "ring_id": RING_A}, turns9, [])
assert "**Turns:** 9" in digest9 and "- **Turn 2 " in digest9 and "- **Turn 9 " in digest9 and "- **Turn 1 " not in digest9
print("REG_37_OK")
PY
if [ $? -eq 0 ]; then pass "SP-7D51A4: post-closure echo guard (no archive append / no index mutation) & digest turn labels from archive position"; else fail "SP-7D51A4 post-closure echo guard & digest turn labels"; fi

echo "=== Result: PASS=$PASS FAIL=$FAIL ==="
[ "$FAIL" -eq 0 ]
