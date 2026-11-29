#!/usr/bin/env python3
"""Blue Lodge Hardened Bounded-Peer Priority FIFO IPC Lease State Machine (v2.2).

Coordinates inference slot leases per endpoint across:
- Local processes (CLI, React loop, Remediation, Cron, Subagents)
- Remote swarm peers over MQTT (via swarm_lease_arbiter.py)
- Remote direct HTTP/curl peers (via george-web /api/ipc/leases/{acquire,renew,release})

Hardening guarantees:
- Atomic fcntl.flock per-endpoint state transitions
- Monotonic fencing token (`lease_epoch`) incremented on every grant/promotion
- Provisional `OFFERED` state (10s claim window) for HTTP waiter promotions (prevents
  abandoned 120s phantom slot deadlocks)
- Strict equal-priority FIFO (newcomers cannot line-jump existing waiters)
- Bounded priority aging (+1 prio / 15s waited, capped at 89 so Human>=90 always wins)
- Relative `ttl_remaining_sec` returned on every wire response (clock-skew immune)
- Tiered class quotas + EWMA RTT latency-based eviction with pinned immunity
- Cooperative `preempted_leases` list returned for immediate PREEMPT signaling
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_MAX_TRACKED_PEERS = 16
DEFAULT_PEER_TTL_SEC = 180
DEFAULT_LEASE_TTL_SEC = 120
DEFAULT_OFFER_WINDOW_SEC = 10
HUMAN_PRIORITY_THRESHOLD = 90
PRIORITY_AGING_INTERVAL_SEC = 15
PRIORITY_AGING_CAP = HUMAN_PRIORITY_THRESHOLD - 1  # 89: never outranks Human>=90

RELATIONSHIP_AGING_CAPS = {
    "local_human": 100,
    "local_lodge": 89,
    "legacy_remote": 89,
    "subordinate": 79,
    "foreign": 69,
}
RELATIONSHIP_SCALE = {
    "local_human": 1.00,
    "local_lodge": 1.00,
    "legacy_remote": 1.00,
    "subordinate": 0.75,
    "foreign": 0.60,
}

SWARM_ADDR_RE = re.compile(r"^[0-9A-Fa-f]{8}:[0-9A-Fa-f]{8}$")
SWARM_RING_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
SWARM_QOS_RE = re.compile(r"^[0-9A-Fa-f]{4}$")

DEFAULT_CLASS_QUOTAS = {
    "full_compute": 4,
    "standalone_endpoint": 4,
    "hybrid_edge": 4,
    "thin_client": 4,
}

VALID_MODES = {"exclusive_1slot", "multi_slot", "cloud_concurrent"}
VALID_PEER_STATES = {"IDLE", "ACTIVE", "OFFERED", "QUEUED", "BACKPRESSURE", "STANDBY", "DRAINING", "OFFLINE"}
EP_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _lodge_dir() -> Path:
    return Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))


def _george_dir() -> Path:
    return Path(os.environ.get("GEORGE_DIR", _lodge_dir() / ".george"))


def _slots_root() -> Path:
    d = _george_dir() / "ipc" / "inference_slots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ep_slug(endpoint_id: str) -> str:
    s = EP_SLUG_RE.sub("_", (endpoint_id or "slot_0").strip()).strip("_")
    return s[:64] or "slot_0"


def _ep_dir(endpoint_id: str) -> Path:
    d = _slots_root() / f"ep_{_ep_slug(endpoint_id)}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _max_tracked_peers() -> int:
    try:
        return max(2, min(int(os.environ.get("IPC_MAX_TRACKED_PEERS", DEFAULT_MAX_TRACKED_PEERS)), 256))
    except ValueError:
        return DEFAULT_MAX_TRACKED_PEERS


def _peer_ttl_sec() -> int:
    try:
        return max(10, int(os.environ.get("IPC_PEER_TTL_SEC", DEFAULT_PEER_TTL_SEC)))
    except ValueError:
        return DEFAULT_PEER_TTL_SEC


def _offer_window_sec() -> int:
    try:
        return max(2, min(int(os.environ.get("IPC_OFFER_WINDOW_SEC", DEFAULT_OFFER_WINDOW_SEC)), 60))
    except ValueError:
        return DEFAULT_OFFER_WINDOW_SEC


def _class_quotas() -> dict[str, int]:
    raw = os.environ.get("SWARM_TIER_QUOTAS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out = dict(DEFAULT_CLASS_QUOTAS)
                for k, v in parsed.items():
                    if k in out:
                        out[k] = max(1, int(v))
                return out
        except Exception:
            pass
    return dict(DEFAULT_CLASS_QUOTAS)


def _local_node_id() -> str:
    env = (os.environ.get("LODGE_NODE_NAME") or os.environ.get("SWARM_NODE_ID") or "").strip()
    if env and env != "master":
        return env
    return socket.gethostname().split(".")[0] or "lodge-node"


def _load_endpoint_concurrency(endpoint_id: str) -> dict[str, Any]:
    ep_json = _george_dir() / "endpoints.json"
    default = {
        "mode": "exclusive_1slot",
        "max_slots": 1,
        "reserve_human_slot": False,
        "lease_ttl_sec": DEFAULT_LEASE_TTL_SEC,
    }
    if not ep_json.is_file():
        return default
    try:
        doc = json.loads(ep_json.read_text(encoding="utf-8"))
        raw_eps = doc.get("endpoints", {})
        ep_iter = raw_eps.values() if isinstance(raw_eps, dict) else raw_eps
        for ep in ep_iter:
            if isinstance(ep, dict) and ep.get("id") == endpoint_id:
                c = ep.get("concurrency") or {}
                mode = str(c.get("mode") or "exclusive_1slot")
                if mode not in VALID_MODES:
                    mode = "exclusive_1slot"
                max_slots = int(c.get("max_slots") or (4 if mode == "cloud_concurrent" else 1))
                if mode == "exclusive_1slot":
                    max_slots = 1
                return {
                    "mode": mode,
                    "max_slots": max(1, max_slots),
                    "reserve_human_slot": bool(c.get("reserve_human_slot", False)),
                    "lease_ttl_sec": max(15, int(c.get("lease_ttl_sec") or DEFAULT_LEASE_TTL_SEC)),
                }
    except Exception:
        pass
    return default


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".lease-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _default_state(endpoint_id: str) -> dict[str, Any]:
    cfg = _load_endpoint_concurrency(endpoint_id)
    return {
        "schema_version": 2,
        "endpoint_id": endpoint_id,
        "mode": cfg["mode"],
        "max_slots": cfg["max_slots"],
        "reserve_human_slot": cfg["reserve_human_slot"],
        "lease_ttl_sec": cfg["lease_ttl_sec"],
        "lease_epoch": 0,  # strictly monotonic fencing token
        "status": "IDLE",
        "standby_reason": "",
        "active_leases": [],
        "waiters": [],
        "peers": {},
        "max_tracked_peers": _max_tracked_peers(),
        "stats": {
            "granted": 0,
            "queued": 0,
            "preempted": 0,
            "expired": 0,
            "offers_expired": 0,
            "spillovers": 0,
            "conflicts": 0,
            "evicted_peers": 0,
        },
        "updated_at": int(time.time()),
    }


def _with_ep_state(endpoint_id: str, fn):
    d = _ep_dir(endpoint_id)
    lock_file = d / ".lock"
    state_file = d / "state.json"
    with open(lock_file, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            if state_file.is_file():
                try:
                    st = json.loads(state_file.read_text(encoding="utf-8"))
                except Exception:
                    st = _default_state(endpoint_id)
            else:
                st = _default_state(endpoint_id)
            st.setdefault("lease_epoch", 0)
            st.setdefault("stats", {}).setdefault("offers_expired", 0)
            cfg = _load_endpoint_concurrency(endpoint_id)
            if not st.get("_mode_override"):
                st["mode"] = cfg["mode"]
                st["max_slots"] = cfg["max_slots"]
                st["reserve_human_slot"] = cfg["reserve_human_slot"]
                st["lease_ttl_sec"] = cfg["lease_ttl_sec"]
            st["max_tracked_peers"] = _max_tracked_peers()
            result, dirty = fn(st)
            if dirty:
                st["updated_at"] = int(time.time())
                _atomic_write_json(state_file, st)
            return result
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _next_epoch(st: dict[str, Any]) -> int:
    st["lease_epoch"] = int(st.get("lease_epoch", 0)) + 1
    return int(st["lease_epoch"])


def _annotate_relative_ttl(lease: dict[str, Any], now_ts: int) -> dict[str, Any]:
    out = dict(lease)
    exp = int(out.get("claim_expires_at") or out.get("expires_at") or now_ts)
    out["ttl_remaining_sec"] = max(0, exp - now_ts)
    return out


def rank_factor(rank: int) -> float:
    """Smooth rank decay: 1.00 at Rank 1-2 down to 0.70 at Rank 16+."""
    r = max(1, int(rank))
    return round(max(0.70, 1.00 - 0.02 * max(0, r - 2)), 4)


def _load_swarm_ring_index() -> tuple[str, set[str], dict[str, int]]:
    """Read (own_ring_id, membership_ring_ids, peer_ranks) from .george/swarm/."""
    swarm_dir = _george_dir() / "swarm"
    own_rid = ""
    mem_rids: set[str] = set()
    st_path = swarm_dir / "state.json"
    if st_path.is_file():
        try:
            st = json.loads(st_path.read_text(encoding="utf-8"))
            own_rid = str((st.get("own_ring") or {}).get("ring_id") or "").strip().upper()
            for m in st.get("memberships") or []:
                mrid = str(m.get("ring_id") or "").strip().upper()
                if mrid:
                    mem_rids.add(mrid)
        except Exception:
            pass
    peer_ranks: dict[str, int] = {}
    peers_path = swarm_dir / "peers.json"
    if peers_path.is_file():
        try:
            pdoc = json.loads(peers_path.read_text(encoding="utf-8"))
            for nid, p in (pdoc.get("peers") or {}).items():
                if isinstance(p, dict) and p.get("rank"):
                    peer_ranks[nid] = int(p["rank"])
        except Exception:
            pass
    return own_rid, mem_rids, peer_ranks


def resolve_scaled_priority(
    raw_priority: int,
    *,
    transport: str = "local",
    node_id: str = "",
    ring_id: str = "",
    sender_rank: int = 0,
    swarm_addr: str = "",
    qos_tag: str = "",
) -> dict[str, Any]:
    """Resolve caller relationship and proportional scaled priority (v2.3).
    Returns dict with keys: ok, reason, relationship, raw_priority, scaled_priority,
    aging_cap, ring_id, sender_rank, rank_factor, swarm_addr, qos_tag.
    """
    raw_p = max(1, min(100, int(raw_priority)))
    rid = (ring_id or "").strip().upper()
    addr = (swarm_addr or "").strip().upper()
    qtag = (qos_tag or "").strip().upper()
    eff_rank = int(sender_rank or 0)

    if addr:
        if not SWARM_ADDR_RE.match(addr):
            return {"ok": False, "decision": "INVALID_SWARM_ADDR", "reason": "invalid_swarm_addr"}
        addr_rid = addr.split(":", 1)[0]
        if rid and rid != addr_rid:
            return {"ok": False, "decision": "RING_ADDR_MISMATCH", "reason": "ring_addr_mismatch"}
        rid = addr_rid

    if qtag:
        if not SWARM_QOS_RE.match(qtag):
            return {"ok": False, "decision": "INVALID_QOS_TAG", "reason": "invalid_qos_tag"}
        qval = int(qtag, 16)
        hop_ttl = qval & 0xF
        if hop_ttl == 0:
            return {"ok": False, "decision": "HOP_TTL_EXHAUSTED", "reason": "hop_ttl_exhausted"}
        q_rank = (qval >> 8) & 0xF
        if eff_rank <= 0 and q_rank > 0:
            eff_rank = q_rank

    local_nid = _local_node_id()
    is_local_transport = (transport or "local") == "local"

    # When no ring_id is supplied: preserve v2.2 local/legacy semantics seamlessly
    if not rid:
        if is_local_transport:
            if raw_p >= HUMAN_PRIORITY_THRESHOLD:
                rel = "local_human"
                scaled = raw_p
            else:
                rel = "local_lodge"
                scaled = min(89, raw_p)
            cap = RELATIONSHIP_AGING_CAPS[rel]
            return {
                "ok": True, "relationship": rel, "raw_priority": raw_p,
                "scaled_priority": scaled, "aging_cap": cap, "ring_id": "",
                "sender_rank": 1, "rank_factor": 1.0, "swarm_addr": addr, "qos_tag": qtag,
            }
        # Legacy v2.2 remote caller without dual-ring headers
        return {
            "ok": True, "relationship": "legacy_remote", "raw_priority": raw_p,
            "scaled_priority": raw_p, "aging_cap": 89, "ring_id": "",
            "sender_rank": eff_rank or 2, "rank_factor": 1.0, "swarm_addr": addr, "qos_tag": qtag,
        }

    # Dual-Ring v2.3 path: ring_id IS present -> resolve against own_ring & memberships (fail-closed!)
    if not SWARM_RING_RE.match(rid):
        return {"ok": False, "decision": "UNKNOWN_RING", "reason": "invalid_ring_id"}

    own_rid, mem_rids, peer_ranks = _load_swarm_ring_index()
    if eff_rank <= 0:
        eff_rank = peer_ranks.get(node_id, 2)

    if rid == own_rid:
        if is_local_transport and (not node_id or node_id == local_nid):
            rel = "local_human" if raw_p >= HUMAN_PRIORITY_THRESHOLD else "local_lodge"
            cap = RELATIONSHIP_AGING_CAPS[rel]
            scaled = raw_p if rel == "local_human" else min(cap, raw_p)
            return {
                "ok": True, "relationship": rel, "raw_priority": raw_p,
                "scaled_priority": scaled, "aging_cap": cap, "ring_id": rid,
                "sender_rank": 1, "rank_factor": 1.0, "swarm_addr": addr, "qos_tag": qtag,
            }
        rel = "subordinate"
        rf = rank_factor(eff_rank)
        cap = RELATIONSHIP_AGING_CAPS[rel]
        scaled = max(1, min(cap, int(round(raw_p * RELATIONSHIP_SCALE[rel] * rf))))
        return {
            "ok": True, "relationship": rel, "raw_priority": raw_p,
            "scaled_priority": scaled, "aging_cap": cap, "ring_id": rid,
            "sender_rank": eff_rank, "rank_factor": rf, "swarm_addr": addr, "qos_tag": qtag,
        }

    if rid in mem_rids:
        rel = "foreign"
        rf = rank_factor(eff_rank)
        cap = RELATIONSHIP_AGING_CAPS[rel]
        scaled = max(1, min(cap, int(round(raw_p * RELATIONSHIP_SCALE[rel] * rf))))
        return {
            "ok": True, "relationship": rel, "raw_priority": raw_p,
            "scaled_priority": scaled, "aging_cap": cap, "ring_id": rid,
            "sender_rank": eff_rank, "rank_factor": rf, "swarm_addr": addr, "qos_tag": qtag,
        }

    # Unrecognized ring_id -> fail-closed rejection!
    return {
        "ok": False,
        "decision": "UNKNOWN_RING",
        "reason": f"unrecognized_ring_id:{rid}",
        "ring_id": rid,
    }


def _effective_waiter_priority(w: dict[str, Any], now_ts: int) -> int:
    base = int(w.get("priority", 0))
    rel = str(w.get("relationship") or "")
    if rel == "local_human" or (not rel and base >= HUMAN_PRIORITY_THRESHOLD):
        return base
    cap = int(w.get("aging_cap") or RELATIONSHIP_AGING_CAPS.get(rel, PRIORITY_AGING_CAP))
    waited = max(0, now_ts - int(w.get("enqueued_at", now_ts)))
    bonus = waited // PRIORITY_AGING_INTERVAL_SEC
    return min(cap, base + bonus)


def _peer_eviction_key(p: dict[str, Any]) -> tuple[int, float, int]:
    """Higher tuple = evicted FIRST (unpinned, higher latency*timeout, older)."""
    pinned = 1 if p.get("pinned") else 0
    rtt = float(p.get("ewma_rtt_ms") if p.get("ewma_rtt_ms") is not None else 500.0)
    to_rate = float(p.get("timeout_rate") or 0.0)
    score = rtt * (1.0 + 2.0 * max(0.0, min(1.0, to_rate)))
    return (-pinned, score, -int(p.get("last_seen", 0)))


def _touch_peer(
    st: dict[str, Any],
    node_id: str,
    *,
    peer_state: str,
    task_id: str = "",
    priority: int = 0,
    lease_id: str = "",
    expires_at: int = 0,
    compute_class: str = "full_compute",
    transport: str = "local",
    conflict_delta: int = 0,
    ewma_rtt_ms: float | None = None,
    pinned: bool | None = None,
    ring_id: str = "",
    relationship: str = "",
    swarm_addr: str = "",
    qos_tag: str = "",
    now_ts: int = 0,
) -> None:
    if not node_id:
        return
    now_ts = now_ts or int(time.time())
    peers = st.setdefault("peers", {})
    prev = peers.get(node_id, {})
    rec = {
        "node_id": node_id,
        "compute_class": compute_class or prev.get("compute_class") or "full_compute",
        "transport": transport or prev.get("transport") or "local",
        "state": peer_state if peer_state in VALID_PEER_STATES else "IDLE",
        "task_id": task_id,
        "priority": int(priority),
        "lease_id": lease_id,
        "expires_at": int(expires_at),
        "ttl_remaining_sec": max(0, int(expires_at) - now_ts) if expires_at else 0,
        "conflict_count": int(prev.get("conflict_count", 0)) + int(conflict_delta),
        "ewma_rtt_ms": round(float(ewma_rtt_ms), 2) if ewma_rtt_ms is not None else prev.get("ewma_rtt_ms"),
        "timeout_rate": float(prev.get("timeout_rate", 0.0)),
        "pinned": bool(pinned) if pinned is not None else bool(prev.get("pinned", False)),
        "ring_id": ring_id or prev.get("ring_id", ""),
        "relationship": relationship or prev.get("relationship", ""),
        "swarm_addr": swarm_addr or prev.get("swarm_addr", ""),
        "qos_tag": qos_tag or prev.get("qos_tag", ""),
        "last_seen": now_ts,
    }
    peers[node_id] = rec
    _enforce_peer_bound(st, now_ts)


def _enforce_peer_bound(st: dict[str, Any], now_ts: int) -> None:
    peers = st.setdefault("peers", {})
    ttl = _peer_ttl_sec()
    active_nodes = {l["node_id"] for l in st.get("active_leases", [])} | {
        w["node_id"] for w in st.get("waiters", [])
    }

    # 1. TTL evict idle non-pinned peers older than peer TTL
    stale = [
        nid for nid, p in peers.items()
        if nid not in active_nodes and not p.get("pinned") and (now_ts - int(p.get("last_seen", 0))) > ttl
    ]
    for nid in stale:
        peers.pop(nid, None)
        st["stats"]["evicted_peers"] = int(st["stats"].get("evicted_peers", 0)) + 1

    # 2. Enforce per-class tiered quotas first (so thin_clients can't evict full_compute)
    quotas = _class_quotas()
    for cclass, qcap in quotas.items():
        members = [p for p in peers.values() if p.get("compute_class") == cclass]
        while len(members) > qcap:
            evictable = [p for p in members if p["node_id"] not in active_nodes and not p.get("pinned")]
            if not evictable:
                break
            evictable.sort(key=_peer_eviction_key, reverse=True)
            victim = evictable[0]["node_id"]
            peers.pop(victim, None)
            members = [p for p in members if p["node_id"] != victim]
            st["stats"]["evicted_peers"] = int(st["stats"].get("evicted_peers", 0)) + 1

    # 3. Enforce global bounded peer cap (evict lowest-tier / highest-latency / oldest unpinned first)
    tier_rank = {"thin_client": 3, "hybrid_edge": 2, "standalone_endpoint": 1, "full_compute": 0}
    cap = int(st.get("max_tracked_peers") or _max_tracked_peers())
    while len(peers) > cap:
        evictable = [p for p in peers.values() if p["node_id"] not in active_nodes and not p.get("pinned")]
        if not evictable:
            evictable = [p for p in peers.values() if not p.get("pinned")]
        if not evictable:
            evictable = list(peers.values())
        evictable.sort(
            key=lambda p: (tier_rank.get(p.get("compute_class", "thin_client"), 3),) + _peer_eviction_key(p),
            reverse=True,
        )
        victim = evictable[0]["node_id"]
        peers.pop(victim, None)
        st["stats"]["evicted_peers"] = int(st["stats"].get("evicted_peers", 0)) + 1


def _reap_expired(st: dict[str, Any], now_ts: int) -> bool:
    changed = False
    alive_leases = []
    for lease in st.get("active_leases", []):
        # Check provisional OFFERED claim expiry first (short 10s window for HTTP polls!)
        is_offer = lease.get("state") == "OFFERED"
        deadline = int(lease.get("claim_expires_at") or lease.get("expires_at") or 0) if is_offer else int(lease.get("expires_at") or 0)
        if deadline <= now_ts:
            if is_offer:
                st["stats"]["offers_expired"] = int(st["stats"].get("offers_expired", 0)) + 1
            else:
                st["stats"]["expired"] = int(st["stats"].get("expired", 0)) + 1
            _touch_peer(
                st,
                lease["node_id"],
                peer_state="IDLE",
                compute_class=lease.get("compute_class", "full_compute"),
                transport=lease.get("transport", "local"),
                now_ts=now_ts,
            )
            changed = True
        else:
            alive_leases.append(lease)
    if changed:
        st["active_leases"] = alive_leases

    alive_waiters = []
    w_changed = False
    for w in st.get("waiters", []):
        if int(w.get("wait_until", 0)) <= now_ts:
            w_changed = True
            _touch_peer(
                st,
                w["node_id"],
                peer_state="IDLE",
                compute_class=w.get("compute_class", "full_compute"),
                transport=w.get("transport", "local"),
                now_ts=now_ts,
            )
        else:
            alive_waiters.append(w)
    if w_changed:
        st["waiters"] = alive_waiters
        changed = True

    if changed:
        _promote_waiters(st, now_ts)

    _enforce_peer_bound(st, now_ts)
    _recompute_status(st)
    return changed


def _available_slots_for_priority(st: dict[str, Any], priority: int) -> int:
    max_slots = int(st.get("max_slots", 1))
    mode = st.get("mode", "exclusive_1slot")
    active = len(st.get("active_leases", []))
    if mode == "exclusive_1slot":
        return max(0, 1 - active)
    if mode == "multi_slot" and st.get("reserve_human_slot") and max_slots > 1 and priority < HUMAN_PRIORITY_THRESHOLD:
        effective_max = max_slots - 1
        return max(0, effective_max - active)
    return max(0, max_slots - active)


def _sort_waiters(st: dict[str, Any], now_ts: int) -> None:
    # Strict Priority FIFO with bounded priority aging
    st["waiters"].sort(
        key=lambda w: (-_effective_waiter_priority(w, now_ts), float(w.get("enqueued_at", 0)), int(w.get("seq", 0)))
    )


def _recompute_status(st: dict[str, Any]) -> None:
    cur = st.get("status", "IDLE")
    if cur in ("STANDBY", "DRAINING"):
        return
    if any(int(l.get("priority", 0)) >= HUMAN_PRIORITY_THRESHOLD for l in st.get("active_leases", [])) and st.get("waiters"):
        st["status"] = "BACKPRESSURE"
    elif st.get("active_leases"):
        st["status"] = "ACTIVE"
    else:
        st["status"] = "IDLE"


def _promote_waiters(st: dict[str, Any], now_ts: int) -> list[dict[str, Any]]:
    """Promote highest-priority waiters. HTTP waiters enter provisional OFFERED
    (10s claim window) to prevent abandoned-client slot deadlocks."""
    if st.get("status") in ("STANDBY", "DRAINING"):
        return []
    _sort_waiters(st, now_ts)
    promoted = []
    remaining = []
    for w in st.get("waiters", []):
        eff_p = _effective_waiter_priority(w, now_ts)
        if _available_slots_for_priority(st, eff_p) > 0:
            ttl = int(w.get("ttl_sec") or st.get("lease_ttl_sec", DEFAULT_LEASE_TTL_SEC))
            is_http = w.get("transport") == "http"
            lease_state = "OFFERED" if is_http else "ACTIVE"
            epoch = _next_epoch(st)
            lease = {
                "lease_id": w.get("lease_id") or f"ls-{now_ts}-{secrets.token_hex(4)}",
                "lease_epoch": epoch,
                "state": lease_state,
                "node_id": w["node_id"],
                "task_id": w["task_id"],
                "priority": int(w["priority"]),
                "raw_priority": int(w.get("raw_priority", w["priority"])),
                "effective_priority": eff_p,
                "relationship": str(w.get("relationship") or ""),
                "aging_cap": int(w.get("aging_cap") or PRIORITY_AGING_CAP),
                "ring_id": str(w.get("ring_id") or ""),
                "sender_rank": int(w.get("sender_rank") or 0),
                "swarm_addr": str(w.get("swarm_addr") or ""),
                "qos_tag": str(w.get("qos_tag") or ""),
                "compute_class": w.get("compute_class", "full_compute"),
                "transport": w.get("transport", "local"),
                "ttl_sec": ttl,
                "granted_at": now_ts,
                "expires_at": now_ts + ttl,
            }
            if is_http:
                lease["claim_expires_at"] = now_ts + _offer_window_sec()
            st["active_leases"].append(lease)
            st["stats"]["granted"] = int(st["stats"].get("granted", 0)) + 1
            _touch_peer(
                st,
                lease["node_id"],
                peer_state=lease_state,
                task_id=lease["task_id"],
                priority=lease["priority"],
                lease_id=lease["lease_id"],
                expires_at=lease.get("claim_expires_at") or lease["expires_at"],
                compute_class=lease["compute_class"],
                transport=lease["transport"],
                ring_id=lease["ring_id"],
                relationship=lease["relationship"],
                swarm_addr=lease["swarm_addr"],
                qos_tag=lease["qos_tag"],
                now_ts=now_ts,
            )
            promoted.append(_annotate_relative_ttl(lease, now_ts))
        else:
            remaining.append(w)
    st["waiters"] = remaining
    _recompute_status(st)
    return promoted


def acquire_lease(
    endpoint_id: str,
    *,
    node_id: str,
    task_id: str,
    priority: int = 50,
    ttl_sec: int = DEFAULT_LEASE_TTL_SEC,
    wait_timeout_sec: int = 60,
    allow_spillover: bool = False,
    compute_class: str = "full_compute",
    transport: str = "local",
    ewma_rtt_ms: float | None = None,
    pinned: bool | None = None,
    ring_id: str = "",
    sender_rank: int = 0,
    swarm_addr: str = "",
    qos_tag: str = "",
    mode_override: str = "",
    max_slots_override: int = 0,
    reserve_human_override: bool | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    # Resolve Dual-Ring relationship & proportional priority scaling (fail-closed on unknown ring!)
    scaling = resolve_scaled_priority(
        priority,
        transport=transport,
        node_id=node_id,
        ring_id=ring_id,
        sender_rank=sender_rank,
        swarm_addr=swarm_addr,
        qos_tag=qos_tag,
    )
    if not scaling.get("ok"):
        return {
            "granted": False,
            "decision": scaling.get("decision", "UNKNOWN_RING"),
            "endpoint_id": endpoint_id,
            "reason": scaling.get("reason", "unrecognized_ring_id"),
            "ring_id": scaling.get("ring_id", ring_id),
        }

    raw_priority = int(scaling["raw_priority"])
    eff_priority = int(scaling["scaled_priority"])
    relationship = str(scaling["relationship"])
    aging_cap = int(scaling["aging_cap"])
    eff_ring_id = str(scaling["ring_id"])
    eff_rank = int(scaling["sender_rank"])
    eff_addr = str(scaling["swarm_addr"])
    eff_qos = str(scaling["qos_tag"])

    def _op(st: dict[str, Any]):
        if mode_override and mode_override in VALID_MODES:
            st["mode"] = mode_override
            st["_mode_override"] = True
        if max_slots_override > 0:
            st["max_slots"] = max_slots_override
            st["_mode_override"] = True
        if reserve_human_override is not None:
            st["reserve_human_slot"] = reserve_human_override
            st["_mode_override"] = True

        _reap_expired(st, now_ts)

        if st["status"] in ("STANDBY", "DRAINING"):
            st["stats"]["conflicts"] = int(st["stats"].get("conflicts", 0)) + 1
            _touch_peer(
                st, node_id, peer_state=st["status"], task_id=task_id, priority=eff_priority,
                compute_class=compute_class, transport=transport, conflict_delta=1,
                ewma_rtt_ms=ewma_rtt_ms, pinned=pinned, ring_id=eff_ring_id,
                relationship=relationship, swarm_addr=eff_addr, qos_tag=eff_qos, now_ts=now_ts,
            )
            return {
                "granted": False,
                "decision": st["status"],
                "endpoint_id": endpoint_id,
                "reason": st.get("standby_reason") or st["status"].lower(),
                "retry_after_sec": 15,
            }, True

        # Idempotent re-acquire / claim of a provisional OFFERED HTTP lease
        for lease in st["active_leases"]:
            if lease["node_id"] == node_id and lease["task_id"] == task_id:
                lease["state"] = "ACTIVE"
                lease.pop("claim_expires_at", None)
                lease["expires_at"] = now_ts + max(10, ttl_sec)
                lease["priority"] = max(int(lease["priority"]), eff_priority)
                _touch_peer(
                    st, node_id, peer_state="ACTIVE", task_id=task_id, priority=lease["priority"],
                    lease_id=lease["lease_id"], expires_at=lease["expires_at"],
                    compute_class=compute_class, transport=transport,
                    ewma_rtt_ms=ewma_rtt_ms, pinned=pinned, ring_id=eff_ring_id,
                    relationship=relationship, swarm_addr=eff_addr, qos_tag=eff_qos, now_ts=now_ts,
                )
                return {
                    "granted": True,
                    "decision": "GRANTED",
                    "endpoint_id": endpoint_id,
                    "relationship": relationship,
                    "raw_priority": raw_priority,
                    "scaled_priority": eff_priority,
                    "aging_cap": aging_cap,
                    "lease": _annotate_relative_ttl(lease, now_ts),
                }, True

        _sort_waiters(st, now_ts)
        # Strict equal-priority FIFO: check whether caller is already front waiter or strictly higher prio
        is_front_waiter = bool(
            st["waiters"]
            and st["waiters"][0]["node_id"] == node_id
            and st["waiters"][0]["task_id"] == task_id
        )
        top_waiter_eff = _effective_waiter_priority(st["waiters"][0], now_ts) if st["waiters"] else -1

        preempted_list: list[dict[str, Any]] = []
        # Local/Human preemption: eff_priority >= HUMAN_PRIORITY_THRESHOLD preempts lowest-priority background lease
        if _available_slots_for_priority(st, eff_priority) == 0 and eff_priority >= HUMAN_PRIORITY_THRESHOLD:
            lower_active = [l for l in st["active_leases"] if int(l.get("priority", 0)) < HUMAN_PRIORITY_THRESHOLD]
            if lower_active:
                lower_active.sort(key=lambda l: (int(l.get("priority", 0)), int(l.get("granted_at", 0))))
                victim = lower_active[0]
                st["active_leases"] = [l for l in st["active_leases"] if l["lease_id"] != victim["lease_id"]]
                st["stats"]["preempted"] = int(st["stats"].get("preempted", 0)) + 1
                preempted_list.append(victim)
                _touch_peer(
                    st, victim["node_id"], peer_state="BACKPRESSURE", task_id=victim["task_id"],
                    priority=victim["priority"], lease_id="", expires_at=0,
                    compute_class=victim.get("compute_class", "full_compute"),
                    transport=victim.get("transport", "local"), conflict_delta=1, now_ts=now_ts,
                )

        # Grant ONLY if slot is free AND (no waiters OR caller is front waiter OR strictly higher priority)
        can_take_now = (not st["waiters"]) or is_front_waiter or (eff_priority > top_waiter_eff)
        if _available_slots_for_priority(st, eff_priority) > 0 and can_take_now:
            epoch = _next_epoch(st)
            lease = {
                "lease_id": f"ls-{now_ts}-{secrets.token_hex(4)}",
                "lease_epoch": epoch,
                "state": "ACTIVE",
                "node_id": node_id,
                "task_id": task_id,
                "priority": int(eff_priority),
                "raw_priority": int(raw_priority),
                "relationship": relationship,
                "aging_cap": aging_cap,
                "ring_id": eff_ring_id,
                "sender_rank": eff_rank,
                "swarm_addr": eff_addr,
                "qos_tag": eff_qos,
                "compute_class": compute_class,
                "transport": transport,
                "ttl_sec": max(10, ttl_sec),
                "granted_at": now_ts,
                "expires_at": now_ts + max(10, ttl_sec),
            }
            st["active_leases"].append(lease)
            st["waiters"] = [w for w in st["waiters"] if not (w["node_id"] == node_id and w["task_id"] == task_id)]
            st["stats"]["granted"] = int(st["stats"].get("granted", 0)) + 1
            _touch_peer(
                st, node_id, peer_state="ACTIVE", task_id=task_id, priority=eff_priority,
                lease_id=lease["lease_id"], expires_at=lease["expires_at"],
                compute_class=compute_class, transport=transport,
                ewma_rtt_ms=ewma_rtt_ms, pinned=pinned, ring_id=eff_ring_id,
                relationship=relationship, swarm_addr=eff_addr, qos_tag=eff_qos, now_ts=now_ts,
            )
            _recompute_status(st)
            return {
                "granted": True,
                "decision": "GRANTED",
                "endpoint_id": endpoint_id,
                "relationship": relationship,
                "raw_priority": raw_priority,
                "scaled_priority": eff_priority,
                "aging_cap": aging_cap,
                "lease": _annotate_relative_ttl(lease, now_ts),
                "preempted_leases": preempted_list,
            }, True

        # Slot is busy or higher/earlier waiter is ahead
        st["stats"]["conflicts"] = int(st["stats"].get("conflicts", 0)) + 1
        if allow_spillover:
            st["stats"]["spillovers"] = int(st["stats"].get("spillovers", 0)) + 1
            _touch_peer(
                st, node_id, peer_state="BACKPRESSURE", task_id=task_id, priority=eff_priority,
                compute_class=compute_class, transport=transport, conflict_delta=1,
                ewma_rtt_ms=ewma_rtt_ms, pinned=pinned, ring_id=eff_ring_id,
                relationship=relationship, swarm_addr=eff_addr, qos_tag=eff_qos, now_ts=now_ts,
            )
            return {
                "granted": False,
                "decision": "BUSY_SPILLOVER",
                "endpoint_id": endpoint_id,
                "relationship": relationship,
                "raw_priority": raw_priority,
                "scaled_priority": eff_priority,
                "aging_cap": aging_cap,
                "active_count": len(st["active_leases"]),
                "waiter_count": len(st["waiters"]),
                "retry_after_sec": 3,
            }, True

        existing = next((w for w in st["waiters"] if w["node_id"] == node_id and w["task_id"] == task_id), None)
        if existing:
            existing["priority"] = max(int(existing["priority"]), eff_priority)
            existing["wait_until"] = now_ts + max(5, wait_timeout_sec)
        else:
            st["stats"]["queued"] = int(st["stats"].get("queued", 0)) + 1
            st["waiters"].append({
                "node_id": node_id,
                "task_id": task_id,
                "priority": int(eff_priority),
                "raw_priority": int(raw_priority),
                "relationship": relationship,
                "aging_cap": aging_cap,
                "ring_id": eff_ring_id,
                "sender_rank": eff_rank,
                "swarm_addr": eff_addr,
                "qos_tag": eff_qos,
                "compute_class": compute_class,
                "transport": transport,
                "ttl_sec": max(10, ttl_sec),
                "enqueued_at": now_ts,
                "seq": int(st["stats"]["queued"]),
                "wait_until": now_ts + max(5, wait_timeout_sec),
            })
        _sort_waiters(st, now_ts)
        pos = next((i + 1 for i, w in enumerate(st["waiters"]) if w["node_id"] == node_id and w["task_id"] == task_id), len(st["waiters"]))
        pstate = "BACKPRESSURE" if any(int(l.get("priority", 0)) >= HUMAN_PRIORITY_THRESHOLD for l in st["active_leases"]) else "QUEUED"
        _touch_peer(
            st, node_id, peer_state=pstate, task_id=task_id, priority=eff_priority,
            compute_class=compute_class, transport=transport, conflict_delta=1,
            ewma_rtt_ms=ewma_rtt_ms, pinned=pinned, ring_id=eff_ring_id,
            relationship=relationship, swarm_addr=eff_addr, qos_tag=eff_qos, now_ts=now_ts,
        )
        _recompute_status(st)
        return {
            "granted": False,
            "decision": "QUEUED",
            "endpoint_id": endpoint_id,
            "relationship": relationship,
            "raw_priority": raw_priority,
            "scaled_priority": eff_priority,
            "aging_cap": aging_cap,
            "queue_position": pos,
            "status": st["status"],
            "retry_after_sec": 2,
        }, True

    return _with_ep_state(endpoint_id, _op)


def renew_lease(
    endpoint_id: str,
    *,
    lease_id: str = "",
    node_id: str = "",
    task_id: str = "",
    ttl_sec: int = DEFAULT_LEASE_TTL_SEC,
    now: float | None = None,
) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op(st: dict[str, Any]):
        _reap_expired(st, now_ts)
        for lease in st["active_leases"]:
            if (lease_id and lease["lease_id"] == lease_id) or (
                node_id and task_id and lease["node_id"] == node_id and lease["task_id"] == task_id
            ):
                lease["state"] = "ACTIVE"
                lease.pop("claim_expires_at", None)
                lease["expires_at"] = now_ts + max(10, ttl_sec)
                _touch_peer(
                    st, lease["node_id"], peer_state="ACTIVE", task_id=lease["task_id"],
                    priority=lease["priority"], lease_id=lease["lease_id"], expires_at=lease["expires_at"],
                    compute_class=lease.get("compute_class", "full_compute"),
                    transport=lease.get("transport", "local"), now_ts=now_ts,
                )
                return {"renewed": True, "endpoint_id": endpoint_id, "lease": _annotate_relative_ttl(lease, now_ts)}, True
        return {"renewed": False, "endpoint_id": endpoint_id, "reason": "lease_not_found"}, False

    return _with_ep_state(endpoint_id, _op)


def release_lease(
    endpoint_id: str,
    *,
    lease_id: str = "",
    node_id: str = "",
    task_id: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op(st: dict[str, Any]):
        _reap_expired(st, now_ts)
        removed = None
        kept = []
        for lease in st["active_leases"]:
            match = (lease_id and lease["lease_id"] == lease_id) or (
                not lease_id and node_id and task_id and lease["node_id"] == node_id and lease["task_id"] == task_id
            ) or (
                not lease_id and not node_id and task_id and lease["task_id"] == task_id
            )
            if match and removed is None:
                removed = lease
            else:
                kept.append(lease)
        st["active_leases"] = kept
        if node_id and task_id:
            st["waiters"] = [w for w in st["waiters"] if not (w["node_id"] == node_id and w["task_id"] == task_id)]
        if removed:
            _touch_peer(
                st, removed["node_id"], peer_state="IDLE", task_id="", priority=0,
                lease_id="", expires_at=0,
                compute_class=removed.get("compute_class", "full_compute"),
                transport=removed.get("transport", "local"), now_ts=now_ts,
            )
        promoted = _promote_waiters(st, now_ts)
        _recompute_status(st)
        return {
            "released": removed is not None,
            "endpoint_id": endpoint_id,
            "released_lease": removed,
            "promoted": promoted,
            "status": st["status"],
        }, True

    return _with_ep_state(endpoint_id, _op)


def control_endpoint(endpoint_id: str, action: str, reason: str = "", now: float | None = None) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op(st: dict[str, Any]):
        _reap_expired(st, now_ts)
        if action == "standby":
            st["status"] = "STANDBY"
            st["standby_reason"] = reason or "standby"
            st["waiters"] = []
        elif action == "drain":
            st["status"] = "DRAINING"
            st["standby_reason"] = reason or "operator_drain"
            st["waiters"] = []
        elif action == "resume":
            st["status"] = "IDLE"
            st["standby_reason"] = ""
            _promote_waiters(st, now_ts)
            _recompute_status(st)
        elif action == "unstick":
            for l in st["active_leases"]:
                _touch_peer(st, l["node_id"], peer_state="IDLE", now_ts=now_ts)
            st["active_leases"] = []
            st["waiters"] = []
            if st["status"] not in ("STANDBY",):
                st["status"] = "IDLE"
            _recompute_status(st)
        else:
            raise ValueError(f"Unknown control action: {action}")
        return {"endpoint_id": endpoint_id, "action": action, "status": st["status"]}, True

    return _with_ep_state(endpoint_id, _op)


def get_status(endpoint_id: str, now: float | None = None) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op(st: dict[str, Any]):
        changed = _reap_expired(st, now_ts)
        view = dict(st)
        view["active_leases"] = [_annotate_relative_ttl(l, now_ts) for l in st.get("active_leases", [])]
        return view, changed

    return _with_ep_state(endpoint_id, _op)


def get_all_statuses(now: float | None = None) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)
    root = _slots_root()
    ep_ids: set[str] = set()
    ep_json = _george_dir() / "endpoints.json"
    if ep_json.is_file():
        try:
            doc = json.loads(ep_json.read_text(encoding="utf-8"))
            raw_eps = doc.get("endpoints", {})
            ep_iter = raw_eps.values() if isinstance(raw_eps, dict) else raw_eps
            for ep in ep_iter:
                if isinstance(ep, dict) and ep.get("id"):
                    ep_ids.add(str(ep["id"]))
        except Exception:
            pass
    for child in root.iterdir():
        if child.is_dir() and child.name.startswith("ep_"):
            sf = child / "state.json"
            if sf.is_file():
                try:
                    d = json.loads(sf.read_text(encoding="utf-8"))
                    ep_ids.add(str(d.get("endpoint_id") or child.name[3:]))
                except Exception:
                    pass
    if not ep_ids:
        ep_ids.add("slot_0")

    endpoints_out = [get_status(eid, now=now_ts) for eid in sorted(ep_ids)]
    peer_map: dict[str, dict[str, Any]] = {}
    for ep in endpoints_out:
        for nid, p in (ep.get("peers") or {}).items():
            prev = peer_map.get(nid)
            if not prev or int(p.get("last_seen", 0)) >= int(prev.get("last_seen", 0)):
                copy = dict(p)
                copy["endpoint_id"] = ep["endpoint_id"]
                peer_map[nid] = copy

    return {
        "now": now_ts,
        "max_tracked_peers": _max_tracked_peers(),
        "class_quotas": _class_quotas(),
        "tracked_peer_count": len(peer_map),
        "peers": sorted(peer_map.values(), key=lambda x: (-int(x.get("priority", 0)), x.get("node_id", ""))),
        "endpoints": endpoints_out,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Blue Lodge Hardened Priority FIFO Lease Manager (v2.2)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_acq = sub.add_parser("acquire")
    p_acq.add_argument("--endpoint", required=True)
    p_acq.add_argument("--node", default="")
    p_acq.add_argument("--task", required=True)
    p_acq.add_argument("--priority", type=int, default=50)
    p_acq.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_SEC)
    p_acq.add_argument("--wait-timeout", type=int, default=60)
    p_acq.add_argument("--allow-spillover", action="store_true")
    p_acq.add_argument("--compute-class", default=os.environ.get("LODGE_COMPUTE_CLASS", "full_compute"))
    p_acq.add_argument("--transport", default="local")
    p_acq.add_argument("--ewma-rtt-ms", type=float, default=None)
    p_acq.add_argument("--pinned", action="store_true", default=None)
    p_acq.add_argument("--ring-id", default="")
    p_acq.add_argument("--sender-rank", type=int, default=0)
    p_acq.add_argument("--swarm-addr", default="")
    p_acq.add_argument("--qos-tag", default="")
    p_acq.add_argument("--mode", default="")
    p_acq.add_argument("--max-slots", type=int, default=0)
    p_acq.add_argument("--reserve-human-slot", action="store_true", default=None)
    p_acq.add_argument("--now", type=float, default=None)

    p_ren = sub.add_parser("renew")
    p_ren.add_argument("--endpoint", required=True)
    p_ren.add_argument("--lease-id", default="")
    p_ren.add_argument("--node", default="")
    p_ren.add_argument("--task", default="")
    p_ren.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_SEC)
    p_ren.add_argument("--now", type=float, default=None)

    p_rel = sub.add_parser("release")
    p_rel.add_argument("--endpoint", required=True)
    p_rel.add_argument("--lease-id", default="")
    p_rel.add_argument("--node", default="")
    p_rel.add_argument("--task", default="")
    p_rel.add_argument("--now", type=float, default=None)

    p_st = sub.add_parser("status")
    p_st.add_argument("--endpoint", required=True)
    p_st.add_argument("--now", type=float, default=None)

    p_all = sub.add_parser("status-all")
    p_all.add_argument("--now", type=float, default=None)

    for act in ("standby", "resume", "drain", "unstick"):
        pa = sub.add_parser(act)
        pa.add_argument("--endpoint", required=True)
        pa.add_argument("--reason", default="")
        pa.add_argument("--now", type=float, default=None)

    args = p.parse_args(argv)
    try:
        if args.cmd == "acquire":
            out = acquire_lease(
                args.endpoint,
                node_id=args.node or _local_node_id(),
                task_id=args.task,
                priority=args.priority,
                ttl_sec=args.ttl,
                wait_timeout_sec=args.wait_timeout,
                allow_spillover=args.allow_spillover,
                compute_class=args.compute_class,
                transport=args.transport,
                ewma_rtt_ms=args.ewma_rtt_ms,
                pinned=args.pinned,
                ring_id=args.ring_id,
                sender_rank=args.sender_rank,
                swarm_addr=args.swarm_addr,
                qos_tag=args.qos_tag,
                mode_override=args.mode,
                max_slots_override=args.max_slots,
                reserve_human_override=args.reserve_human_slot,
                now=args.now,
            )
            print(json.dumps(out))
            return 0 if out.get("granted") else 2
        elif args.cmd == "renew":
            out = renew_lease(
                args.endpoint, lease_id=args.lease_id,
                node_id=args.node or _local_node_id(), task_id=args.task,
                ttl_sec=args.ttl, now=args.now,
            )
            print(json.dumps(out))
            return 0 if out.get("renewed") else 2
        elif args.cmd == "release":
            out = release_lease(
                args.endpoint, lease_id=args.lease_id,
                node_id=args.node or _local_node_id(), task_id=args.task,
                now=args.now,
            )
            print(json.dumps(out))
            return 0
        elif args.cmd == "status":
            print(json.dumps(get_status(args.endpoint, now=args.now)))
            return 0
        elif args.cmd == "status-all":
            print(json.dumps(get_all_statuses(now=args.now)))
            return 0
        elif args.cmd in ("standby", "resume", "drain", "unstick"):
            print(json.dumps(control_endpoint(args.endpoint, args.cmd, reason=args.reason, now=args.now)))
            return 0
        return 1
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
