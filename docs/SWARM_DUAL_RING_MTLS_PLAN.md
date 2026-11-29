---
title: "Dual-Ring Federated Swarm, Multi-Byte Addressing, Priority Scaling & Automated Swarm CA Plan"
description: "Approved architecture and execution plan for Blue Lodge Swarm v2.3: dedicated automated Swarm CA on George, key-never-leaves-node CSR mTLS enrollment, bounded dual-ring topology, 8B+2B wire addressing, blended tier+latency ranking, and proportional FIFO IPC priority scaling."
subsystem: "agents"
tags:
  - swarm
  - mqtt
  - mtls
  - pki
  - fifo-ipc
  - addressing
  - plan
okf_id: "urn:blue-lodge:doc:swarm-dual-ring-mtls-plan"
related:
  - "[[INDEX]]"
  - "[[INFERENCE_FABRIC]]"
  - "[[MODELS]]"
---

# Blue Lodge Swarm v2.3 — Dual-Ring mTLS Architecture & Execution Plan

> [!IMPORTANT]
> **Execution Owner:** **George** (Cluster Master, WSL2 mirrored networking) leads implementation alongside its live `:8883` mTLS Mosquitto broker and pushes to `develop`. **Hiram** (WSL2 NAT + k3s) then pulls `develop`, rebuilds `george-web`, enrolls via CSR, hosts `ring_hiram` over George's mTLS broker, and runs the live two-node validation suite.

---

## 1. Agreed Architectural Decisions (Design Tree Summary)

| Decision Branch | Locked-In Design |
| --- | --- |
| **1. Ring Cardinality** | **Bounded Many-to-Many (Two Ring Buffers):** Every node has `1` **Own Master Ring** (`own_ring`, Master fixed at Rank 1, bounded by per-tier quotas) + `1` **Foreign Memberships Ring Buffer** (`memberships`, capped at `K=8` foreign rings, each with its own `broker_url`, per-ring HMAC PSK, and mTLS trust material). |
| **2. Wire Addressing** | **Split 8-Byte Immutable Address + 2-Byte Dynamic QoS/Routing Tag:** Immutable 64-bit address `[ring_id: 4B][node_id: 4B]` (SHA-256 derived, zero registry) paired with a mutable 16-bit routing header `[tier: 4b \| rank: 4b][rel_flags: 4b \| hop_ttl: 4b]`. Wi-Fi latency shifts never mutate identity, active leases, replay bitmaps, or direct MQTT topics. |
| **3. Ring Ranking** | **Blended Tier + Latency Composite Score → Dense Rank `2..N`:** Master is always Rank `1`. Non-master peers score `tier_base - min(30, effective_rtt_ms / 10)` (`full_compute=100`, `standalone_endpoint=75`, `hybrid_edge=50`, `thin_client=25`; `effective_rtt_ms = ewma_rtt_ms * (1 + 2 * timeout_rate)`) with `20% / 15ms` hysteresis + `60s` dwell protection. Dense ranking packs `2..N` with no gaps in partial/uneven rings. |
| **4. FIFO Priority Scaling** | **Proportional Scaling + Hard Human Wall (`>= 90`):** Local Human `90–100` (hard preemption, immune to aging); Local Lodge `1.00x` (`0–89`, aging cap `89`); Subordinate (request carrying `ring_id == my own_ring_id`) `0.75x * rank_factor(rank)` (aging cap `79`); Foreign Ring Member (`ring_id` in `memberships`) `0.60x * rank_factor(rank)` (aging cap `69`). |
| **5. Automated Swarm CA** | **Dedicated Swarm CA Hosted on George (Not Hiram's k3s CA):** ECDSA P-256 Root CA (`0600` in `.george/certs/swarm/ca/`) + TLS 1.3 mTLS Mosquitto on `:8883` (`require_certificate true`, `use_identity_as_username true`, per-CN ACLs). **Key-Never-Leaves-Node CSR Enrollment** via `/api/swarm/enroll` (plus air-gapped CLI stdin/file CSR mode). |
| **6. Transport Topology** | **Transport-Agnostic Logical Rings:** Works identically across native Linux, WSL2 (mirrored or NAT), k3s, Docker, and mobile/Termux. Each ring carries its own `broker_url`, `bl/<ring_id>/#` topic namespace, and per-ring HMAC PSK. NAT/k3s/mobile nodes (like Hiram) can still be full Rank 1 Masters of their own logical ring riding over George's `:8883` mTLS broker. |

---

## 2. Wire Specification: 8-Byte Immutable Address + 2-Byte QoS/Routing Tag

### 2.1 Immutable 8-Byte Address (`uint64`, hex `RRRRRRRR:NNNNNNNN`)

```text
Byte:   0    1    2    3    4    5    6    7
      [     ring_id (32b)   ][    node_id (32b)    ]
```

- `ring_id` (`4B`, big-endian `uint32`): First 4 bytes of `SHA-256("bl-ring:" + master_ca_or_node_pubkey_fingerprint + ":" + ring_slug)`. Collision-free without a central registry.
- `node_id` (`4B`, big-endian `uint32`): First 4 bytes of `SHA-256("bl-node:" + node_cert_pubkey_fingerprint)`. Embedded into the node's signed mTLS certificate as a SAN URI: `urn:blue-lodge:addr:<RRRRRRRR>:<NNNNNNNN>`.
- **Immutability invariant:** Because neither `ring_id` nor `node_id` encodes latency or rank, active leases, 64-bit sliding replay bitmaps, Mosquitto ACLs, and `bl/<ring_id>/agent/direct/<node_id>` topics never break when Wi-Fi jitter reorders peers.

### 2.2 Dynamic 2-Byte QoS / Routing Tag (`uint16`, hex `TRFH`)

```text
Bit:   15..12      11..8       7..4          3..0
      [ tier:4b ][ rank:4b ][ rel_flags:4b ][ hop_ttl:4b ]
```

- `tier` (`4b`): `0x0 = master/local`, `0x1 = full_compute`, `0x2 = standalone_endpoint`, `0x3 = hybrid_edge`, `0x4 = thin_client`.
- `rank` (`4b`): `0x1` = Ring Master (fixed); `0x2..0xF` = dense composite rank inside `ring_id` (`0xF` saturates ranks >= 15).
- `rel_flags` (`4b` bitmask): `bit0 = own_lodge`, `bit1 = subordinate_of_target`, `bit2 = pinned`, `bit3 = preemptible`.
- `hop_ttl` (`4b`): Initialized to `3` (max cross-ring hops), decremented on every forward; frames with `hop_ttl == 0` are rejected to guarantee zero cross-ring delegation loops during symmetric peering (`George ↔ Hiram`).

**Transport bindings:**
- **MQTT JSON envelope:** carries `"addr": "RRRRRRRR:NNNNNNNN"`, `"qos_tag": "TRFH"`, plus existing HMAC-SHA256 signature binding `_topic` + `ring_id` + `addr` + `qos_tag`.
- **Direct HTTP IPC headers:** `X-Lodge-Swarm-Addr: RRRRRRRR:NNNNNNNN` and `X-Lodge-Swarm-QoS: TRFH`.
- **Future binary/radio frames (LoRa/SDR):** raw 10-byte prefix (`8B addr + 2B qos_tag`).

---

## 3. Dual-Ring State Model & Blended Ranking

### 3.1 Two Bounded Ring Buffers (`.george/swarm/state.json` v3)

```json
{
  "schema_version": 3,
  "node_id": "george",
  "node_addr_fp": "7B14C901",
  "own_ring": {
    "ring_id": "A3F10C22",
    "slug": "george-lodge",
    "broker_url": "tls://<GEORGE_LAN_IP>:8883",
    "tls_mode": "mtls",
    "ca_file": ".george/certs/swarm/ca/ca.crt",
    "cert_file": ".george/certs/swarm/nodes/george.crt",
    "key_file": ".george/certs/swarm/nodes/george.key",
    "psk_key_ref": "SWARM_RING_PSK_A3F10C22",
    "tier_quotas": { "full_compute": 4, "standalone_endpoint": 4, "hybrid_edge": 4, "thin_client": 4 },
    "peers": {}
  },
  "memberships_max": 8,
  "memberships": [
    {
      "ring_id": "9D04E11A",
      "slug": "hiram-lodge",
      "master_node": "hiram",
      "broker_url": "tls://<GEORGE_LAN_IP>:8883",
      "tls_mode": "mtls",
      "ca_file": ".george/certs/swarm/rings/9D04E11A/ca.crt",
      "cert_file": ".george/certs/swarm/rings/9D04E11A/client.crt",
      "key_file": ".george/certs/swarm/rings/9D04E11A/client.key",
      "psk_key_ref": "SWARM_RING_PSK_9D04E11A",
      "assigned_rank": 2,
      "joined_at": 1795700000
    }
  ]
}
```

- Auto-migrates v2 `state.json` cleanly on load without breaking existing tests.
- Every per-ring PSK lives exclusively in `.george/keys.conf` (`0600`) under `SWARM_RING_PSK_<RING_ID>` (never in `state.json` or process `argv`).
- Eviction on `memberships` (when full at `K=8`) drops the lowest-activity unpinned foreign ring; eviction on `own_ring.peers` respects per-tier quotas + pinned immunity + `20%/15ms` hysteresis + `60s` dwell.

### 3.2 Deterministic Blended Ranking Formula

1. **Master:** Always **Rank 1** (`score = +inf`).
2. **Effective Latency:** `eff_rtt = ewma_rtt_ms * (1.0 + 2.0 * timeout_rate)`.
3. **Composite Score:**
   - `tier_base`: `full_compute = 100`, `standalone_endpoint = 75`, `hybrid_edge = 50`, `thin_client = 25`.
   - `latency_penalty = min(30.0, eff_rtt / 10.0)`.
   - `score = tier_base - latency_penalty`.
4. **Dense Rank Assignment (`2..N`):** Sort admitted peers in descending `score` order (tie-break by lower `eff_rtt`, then lexical `node_id` for determinism) and assign contiguous ranks `2, 3, ..., N`.
   - Partial or uneven rings pack densely (`1, 2, 3` — never dead gaps).
   - Rank swaps require the challenger to beat the incumbent by `>= 20%` OR `>= 15ms` equivalent (`>= 1.5` score points) after `60s` dwell so Wi-Fi jitter never flaps ranks.

---

## 4. Hierarchical Proportional Priority Scaling (`lib/ipc/lease_manager.py`)

When an inference lease request arrives with `(raw_priority, ring_id, sender_rank)`:

| Caller Relationship | Condition | Effective Base Priority | Aging Cap (`+1 / 15s`) | Preempts |
| --- | --- | --- | --- | --- |
| **Local Human** | `local` & `raw >= 90` | `raw` (`90–100`) | Uncapped (`90–100`) | All non-human leases immediately (`BACKPRESSURE`) |
| **Local Lodge Ops** | `local` & `raw < 90` | `raw * 1.00` (`1–89`) | `89` | Never preempts Local Human |
| **Subordinate Peer** | `ring_id == own_ring.ring_id` | `round(raw * 0.75 * rank_factor(rank))` | `79` | Never outranks Local Human or aged Local Lodge (`80–89`) |
| **Foreign Ring Peer** | `ring_id` in `memberships` | `round(raw * 0.60 * rank_factor(rank))` | `69` | Never outranks aged Subordinate (`70–79`) or Local Lodge |
| **Unknown Ring** | `ring_id` not recognized | **Rejected (fail-closed)** | — | — |

Where `rank_factor(rank)` decays smoothly from `1.00` at Rank 1–2 down to `0.70` at Rank 16:
`rank_factor(r) = max(0.70, 1.00 - 0.02 * max(0, r - 2))`

**Symmetric Peering Rule:** When George is in Hiram's `own_ring` AND Hiram is in George's `own_ring`, the **HMAC-bound `ring_id`** on the request selects the exact relationship (`own_ring` → Subordinate `0.75x`, foreign ring → Foreign `0.60x`) — zero ambiguity and tamper-proof.

---

## 5. Automated Dedicated Swarm CA & CSR Enrollment (Hosted on George)

### 5.1 PKI Layout (`.george/certs/swarm/`, mode `0700` dir / `0600` keys)

```text
.george/certs/swarm/
├── ca/
│   ├── ca.key          # ECDSA P-256 Root CA key (0600, stays ONLY on CA host)
│   ├── ca.crt          # 10-year self-signed Swarm Root CA cert
│   ├── crl.pem         # Revocation list (reloaded into Mosquitto on revoke)
│   └── serial.txt
├── broker/
│   ├── broker.key      # ECDSA P-256 Mosquitto server key (0600)
│   └── broker.crt      # 365-day cert with SANs: George LAN IP, Tailscale IP, hostname, localhost
└── rings/<ring_id>/
    ├── ca.crt          # Trusted CA for this ring's broker
    ├── client.key      # Node's locally-generated ECDSA P-256 key (0600, NEVER leaves node)
    └── client.crt      # Signed cert: CN=<node_name>, SAN URI urn:blue-lodge:addr:<RRRRRRRR>:<NNNNNNNN>
```

### 5.2 Key-Never-Leaves-Node CSR Enrollment Flow

1. **George (CA + Broker Host)** runs automated bootstrap (`lib/agents/swarm_ca.py init-ca` + `setup-broker`):
   - Mints ECDSA P-256 Swarm CA + `broker.{crt,key}` + George's own `client.{crt,key}`.
   - Generates hardened Mosquitto config (`listener 8883 0.0.0.0`, `tls_version tlsv1.3`, `require_certificate true`, `use_identity_as_username true`, `allow_anonymous false`, `crlfile`, plus per-CN ACL file restricting each node to `bl/<ring_id>/#` for rings it belongs to).
2. **George mints a single-use Invite Token** (`/swarm invite --for hiram --ttl 600`):
   - Contains `{ring_id, ring_slug, broker_url, enroll_url, ca_sha256_pin, one_time_token, psk}` — **no private key**.
3. **Hiram joins** (`/swarm join --stdin` or Fabric Console):
   - Generates its own ECDSA P-256 `client.key` (`0600`) locally + CSR (`CN=hiram`).
   - Sends `{one_time_token, csr_pem, node_id, compute_class}` to George's `POST /api/swarm/enroll` (validating George's `ca_sha256_pin`), **OR** runs offline `--csr-out` / `--cert-in` for air-gapped nodes.
   - George validates and burns the one-time token, signs the CSR with the Swarm CA (injecting `urn:blue-lodge:addr:<RRRRRRRR>:<NNNNNNNN>`), updates Mosquitto's ACL file (`SIGHUP`), and returns `{ca_pem, client_cert_pem, addr, ring_id}`.
   - Hiram writes `ca.crt` + `client.crt` into `.george/certs/swarm/rings/<ring_id>/`, saves the per-ring PSK into `.george/keys.conf` (`0600`), and starts `swarm_daemon.py` outbound to `tls://<GEORGE_LAN_IP>:8883`!

---

## 6. Phased Execution Plan & Node Ownership

### Phase 1 — George Leads Implementation (on `develop`)

1. **Automated Swarm CA & Mosquitto `:8883` mTLS Tooling:**
   - Create `lib/agents/swarm_ca.py` (`init-ca`, `issue-broker`, `sign-csr`, `revoke`, `write-mosquitto-config`, `sync-acl` — stdlib + `openssl` CLI, zero external Python deps).
   - Add `POST /api/swarm/enroll` (one-time-token gated, argv-only, rate-limited) in `web/src/routes/fabric.rs` + `mod.rs`.
   - Run automated CA + `:8883` mTLS Mosquitto bootstrap on George (WSL2 mirrored LAN IP) and verify `openssl s_client` rejects unauthenticated clients and accepts `george.crt`.
2. **Dual-Ring Protocol, 8B+2B Addressing & Blended Ranking:**
   - Upgrade `lib/agents/swarm_protocol.py` to schema v3 (`own_ring` + bounded `memberships[K=8]`), 8-byte `[ring_id:4B][node_id:4B]` + 2-byte `[tier|rank][rel_flags|hop_ttl]` codecs, HMAC binding over `ring_id + addr + qos_tag`, and blended tier+latency dense ranking `2..N` with hysteresis.
   - Upgrade `lib/agents/swarm_daemon.py` to subscribe across `own_ring` + all `memberships` (grouping connections by unique `(broker_url, ca_file, cert_file)` so multiple logical rings on George's `:8883` broker share one multiplexed mTLS connection!).
3. **Proportional FIFO IPC Priority Scaling:**
   - Upgrade `lib/ipc/lease_manager.py` and `lib/ipc/swarm_lease_arbiter.py` to resolve relationship (`local_human`, `local_lodge`, `subordinate`, `foreign`) from `(ring_id, sender_rank)`, apply `1.0x / 0.75x / 0.60x * rank_factor`, enforce per-band aging caps (`89 / 79 / 69`), and pass `X-Lodge-Swarm-Addr` / `X-Lodge-Swarm-QoS` headers.
4. **CLI, Fabric Console UI & Unit Tests:**
   - Expose `/swarm ca-init`, `/swarm enroll`, `/swarm rings`, `/swarm ranks` in `commands/swarm.sh` + `web/static/js/fabric.js` (pure DOM, zero `innerHTML`/`alert`/`confirm`).
   - Add `tests/test_swarm_dual_ring_mtls.sh` testing CA init, CSR sign & revoke, 8B+2B codecs, `hop_ttl` cycle drop, blended ranking with partial rings & hysteresis, proportional priority scaling & aging caps, and symmetric peering disambiguation.
   - Commit (OKF auto-synced via `.githooks/pre-commit`) and push to `origin/develop`.

### Phase 2 — Hiram Pulls, Enrolls & Validates Live Two-Node Mesh

1. On **Hiram**: `git pull origin develop`, run `bash tests/test_swarm_dual_ring_mtls.sh` + existing 5 swarm test suites, rebuild & roll out `george-web:latest` in k3s.
2. **CSR Enrollment (George → Hiram):** George mints a one-time invite for `hiram`; Hiram generates its local private key + CSR inside `george-web`, completes mTLS enrollment against George's `:8883` broker, and verifies `hiram.key` never left Hiram.
3. **Symmetric Logical Ring (`ring_hiram` over George's Broker):** Hiram initializes `ring_hiram` (Rank 1 Master) using George's `:8883` broker as transport relay, mints an invite for George, and George joins `ring_hiram` as Rank 2.
4. **Live End-to-End Verification Checklist:**
   - **mTLS Negative Test:** Untrusted client / plaintext `:1883` rejected by George's broker; revoked cert rejected via CRL.
   - **MQTT Mesh Ping & DM:** `/swarm ping` and `/swarm dm` succeed bidirectionally (`George ↔ Hiram`) with HLC/RTT metrics and immutable 8-byte addresses logged.
   - **Priority Scaling & Preemption Test:** Verify equal-priority tasks queue `Local Lodge > Subordinate (0.75x) > Foreign Ring (0.60x)`, urgent subordinate beats trivial local background cron, and Local Human (`>= 90`) immediately preempts both with `BACKPRESSURE`.
   - **Discord Peer Collaboration Test:** Trigger a `@George ↔ @Hiram` Discord turn and verify `SWARM_PEER_TOOL_TRUST=full_trust` completes with zero Tyler Gate penalties.
