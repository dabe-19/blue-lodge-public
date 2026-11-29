#!/usr/bin/env python3
"""Blue Lodge Sovereign Swarm Protocol (v2.3 Dual-Ring mTLS + 8B/2B Addressing):
- Fail-closed HMAC-SHA256 with topic + cluster_id + ring_id + addr + qos_tag binding
- Immutable 8-byte address [ring_id:4B][node_id:4B] + mutable 2-byte QoS tag [tier|rank][rel_flags|hop_ttl]
- Bounded Dual-Ring topology (schema v3): 1 own_ring + memberships[K=8] with per-ring 0600 PSKs
- Blended tier + effective latency composite scoring -> dense ranks 2..N with hysteresis & dwell
- Per-peer monotonic (boot_epoch, seq) + 64-bit sliding replay bitmap (WireGuard pattern)
- Hybrid Logical Clock (HLC) for causal ordering across skewed nodes
- Monotonic RTT Echo + Cristian's Algorithm soft clock offset (zero OS NTP required)
- Tiered Class Relationship Quotas + EWMA RTT Latency Eviction with hysteresis & pinned immunity
- Recruit Timeout + Increasing Fibonacci Backoff Cooldown + Anti-Sybil global token bucket
- Stdin JSON secret ingress (zero PSK/invite tokens in subprocess argv)

Python stdlib only. Secrets live exclusively in $GEORGE_DIR/keys.conf (mode 0600).
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

FIBONACCI_STEPS = [1, 1, 2, 3, 5, 8, 13, 21, 34, 55]
DEFAULT_RECRUIT_TIMEOUT_SEC = 120
DEFAULT_COOLDOWN_BASE_SEC = 60
REPLAY_WINDOW_SEC = 60
SLIDING_WINDOW_BITS = 64
NONCE_RING_MAX = 2048

MAX_PENDING_RECRUITS = 8
MAX_COOLDOWN_ENTRIES = 256
GLOBAL_RECRUIT_BUCKET_MAX = 10
GLOBAL_RECRUIT_BUCKET_WINDOW_SEC = 60
MEMBERSHIPS_MAX = 8

DEFAULT_TIER_QUOTAS = {
    "full_compute": 4,
    "standalone_endpoint": 4,
    "hybrid_edge": 4,
    "thin_client": 4,
}
TIER_BASE_SCORE = {
    "full_compute": 100.0,
    "standalone_endpoint": 75.0,
    "hybrid_edge": 50.0,
    "thin_client": 25.0,
}
TIER_TO_CODE = {
    "master": 0x0,
    "local": 0x0,
    "full_compute": 0x1,
    "standalone_endpoint": 0x2,
    "hybrid_edge": 0x3,
    "thin_client": 0x4,
}
CODE_TO_TIER = {
    0x0: "master",
    0x1: "full_compute",
    0x2: "standalone_endpoint",
    0x3: "hybrid_edge",
    0x4: "thin_client",
}
REL_FLAG_OWN_LODGE = 0x1
REL_FLAG_SUBORDINATE = 0x2
REL_FLAG_PINNED = 0x4
REL_FLAG_PREEMPTIBLE = 0x8
DEFAULT_HOP_TTL = 3

LATENCY_HYSTERESIS_RATIO = 0.20  # newcomer must beat victim by >=20%
LATENCY_HYSTERESIS_MIN_MS = 15.0  # or at least 15ms
RANK_SWAP_SCORE_HYSTERESIS = 1.5  # equivalent to 15ms penalty shift
MIN_PEER_DWELL_SEC = 60

NODE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
CLUSTER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
REQUEST_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")
RING_ID_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
NODE_FP_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
ADDR_RE = re.compile(r"^[0-9A-Fa-f]{8}:[0-9A-Fa-f]{8}$")
QOS_TAG_RE = re.compile(r"^[0-9A-Fa-f]{4}$")

VALID_RECRUIT_POLICIES = {"ask_operator", "auto_accept_psk", "deny_all"}
VALID_PEER_TOOL_TRUST = {"full_trust", "ops_only", "reputation_gated"}
VALID_TLS_MODES = {"none", "tls", "mtls"}
VALID_TRANSPORTS = {"tailscale", "lan", "wan", "radio", "hybrid"}
VALID_COMPUTE_CLASSES = {"full_compute", "standalone_endpoint", "hybrid_edge", "thin_client"}


def _lodge_dir() -> Path:
    return Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))


def _george_dir() -> Path:
    return Path(os.environ.get("GEORGE_DIR", _lodge_dir() / ".george"))


def _swarm_dir() -> Path:
    d = _george_dir() / "swarm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _keys_path() -> Path:
    return _george_dir() / "keys.conf"


def _mono_ms() -> int:
    return int(time.monotonic_ns() // 1_000_000)


def _wall_ms() -> int:
    return int(time.time() * 1000)


def _local_node_id() -> str:
    env = (os.environ.get("LODGE_NODE_NAME") or os.environ.get("SWARM_NODE_ID") or "").strip()
    if env and env != "master" and NODE_ID_RE.match(env):
        return env
    for p in (_george_dir() / "configs" / "lodge.conf", _george_dir() / "lodge.conf"):
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("LODGE_NODE_NAME="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v and v != "master" and NODE_ID_RE.match(v):
                        return v
    h = socket.gethostname().split(".")[0]
    return re.sub(r"[^a-zA-Z0-9._-]", "-", h)[:64] or "lodge-node"


def _atomic_write_json(path: Path, data: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=False)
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


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _with_lock(name: str, fn):
    lp = _swarm_dir() / f".{name}.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


# ── Secret / PSK management (flock-protected keys.conf mode 0600) ───────────

def read_secret(key_name: str) -> str:
    val = os.environ.get(key_name, "").strip()
    if val:
        return val
    kp = _keys_path()
    if not kp.is_file():
        return ""
    for line in kp.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == key_name:
            return v.strip().strip('"').strip("'")
    return ""


def save_secret(key_name: str, value: str) -> None:
    if not re.match(r"^[A-Z0-9_]{2,64}$", key_name):
        raise ValueError("Invalid secret key name")

    def _op():
        kp = _keys_path()
        kp.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if kp.is_file():
            lines = kp.read_text(encoding="utf-8", errors="replace").splitlines()
        clean_val = value.replace("\r", "").replace("\n", "")
        updated = False
        out: list[str] = []
        for line in lines:
            if line.strip().startswith(f"{key_name}="):
                out.append(f'{key_name}="{clean_val}"')
                updated = True
            else:
                out.append(line)
        if not updated:
            out.append(f'{key_name}="{clean_val}"')
        fd, tmp_name = tempfile.mkstemp(prefix=".keys-", dir=str(kp.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, kp)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    _with_lock("keys", _op)


def get_or_create_psk() -> str:
    psk = read_secret("SWARM_CLUSTER_PSK")
    if psk:
        return psk
    psk = secrets.token_hex(32)
    save_secret("SWARM_CLUSTER_PSK", psk)
    return psk


def ring_psk_key_name(ring_id: str) -> str:
    rid = (ring_id or "").strip().upper()
    if not RING_ID_RE.match(rid):
        raise ValueError(f"Invalid ring_id for PSK key: {ring_id!r}")
    return f"SWARM_RING_PSK_{rid}"


def get_ring_psk(ring_id: str = "") -> str:
    rid = (ring_id or "").strip().upper()
    if rid and RING_ID_RE.match(rid):
        v = read_secret(f"SWARM_RING_PSK_{rid}")
        if v:
            return v
    return read_secret("SWARM_CLUSTER_PSK")


def save_ring_psk(ring_id: str, psk: str) -> str:
    kname = ring_psk_key_name(ring_id)
    save_secret(kname, psk)
    return kname


def get_or_create_ring_psk(ring_id: str) -> str:
    kname = ring_psk_key_name(ring_id)
    existing = read_secret(kname)
    if existing:
        return existing
    fallback = read_secret("SWARM_CLUSTER_PSK")
    psk = fallback if fallback else secrets.token_hex(32)
    save_secret(kname, psk)
    return psk


# ── 8-Byte Immutable Address & 2-Byte Dynamic QoS/Routing Tag Codecs ────────

def derive_ring_id(master_fp_or_node: str, ring_slug: str) -> str:
    """Derive deterministic 4-byte (8-hex) immutable ring_id without central registry."""
    seed = f"bl-ring:{master_fp_or_node.strip()}:{ring_slug.strip()}".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()[:8].upper()


def derive_node_id_hex(pubkey_fp_or_node: str) -> str:
    """Derive deterministic 4-byte (8-hex) immutable node_id fingerprint."""
    seed = f"bl-node:{pubkey_fp_or_node.strip()}".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()[:8].upper()


def local_node_addr_fp(node_id: str | None = None) -> str:
    """Resolve local node's 4-byte hex fingerprint (DER SPKI SHA-256 matching swarm_ca.py, else node_id)."""
    nid = node_id or _local_node_id()
    cert_p = _george_dir() / "certs" / "swarm" / "nodes" / f"{nid}.crt"
    if cert_p.is_file():
        try:
            r_pub = subprocess.run(
                ["openssl", "x509", "-in", str(cert_p), "-pubkey", "-noout"],
                capture_output=True, check=True, timeout=5,
            )
            r_der = subprocess.run(
                ["openssl", "pkey", "-pubin", "-outform", "DER"],
                input=r_pub.stdout, capture_output=True, check=True, timeout=5,
            )
            pub_fp = hashlib.sha256(r_der.stdout).hexdigest().lower()
            return derive_node_id_hex(pub_fp)
        except Exception:
            pass
    return derive_node_id_hex(nid)


def format_addr(ring_id: str, node_id_hex: str) -> str:
    r = (ring_id or "").strip().upper()
    n = (node_id_hex or "").strip().upper()
    if not RING_ID_RE.match(r):
        raise ValueError(f"Invalid ring_id: {ring_id!r}")
    if not NODE_FP_RE.match(n):
        raise ValueError(f"Invalid node_id_hex: {node_id_hex!r}")
    return f"{r}:{n}"


def parse_addr(addr: str) -> tuple[str, str]:
    s = (addr or "").strip().upper()
    if not ADDR_RE.match(s):
        raise ValueError(f"Invalid 8-byte swarm address: {addr!r}")
    r, n = s.split(":", 1)
    return r, n


def pack_addr_bytes(ring_id: str, node_id_hex: str) -> bytes:
    r, n = parse_addr(format_addr(ring_id, node_id_hex))
    return struct.pack(">II", int(r, 16), int(n, 16))


def unpack_addr_bytes(raw: bytes) -> tuple[str, str]:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 8:
        raise ValueError("Address binary payload must be exactly 8 bytes")
    r_int, n_int = struct.unpack(">II", raw)
    return f"{r_int:08X}", f"{n_int:08X}"


def encode_qos_tag(
    tier: str | int = "full_compute",
    rank: int = 2,
    rel_flags: int = 0,
    hop_ttl: int = DEFAULT_HOP_TTL,
) -> str:
    """Pack mutable 2-byte QoS/routing tag: [tier:4b][rank:4b][rel_flags:4b][hop_ttl:4b]."""
    if isinstance(tier, int):
        t_code = max(0, min(0xF, tier))
    else:
        t_code = TIER_TO_CODE.get(str(tier or "").strip().lower(), 0x1)
    r_code = max(0, min(0xF, int(rank)))
    f_code = max(0, min(0xF, int(rel_flags)))
    h_code = max(0, min(0xF, int(hop_ttl)))
    val = (t_code << 12) | (r_code << 8) | (f_code << 4) | h_code
    return f"{val:04X}"


def decode_qos_tag(tag: str | int) -> dict[str, Any]:
    """Decode 2-byte QoS/routing tag (4-hex string or uint16)."""
    if isinstance(tag, int):
        if tag < 0 or tag > 0xFFFF:
            raise ValueError(f"QoS tag out of uint16 range: {tag}")
        val = tag
    else:
        s = str(tag or "").strip().upper()
        if not QOS_TAG_RE.match(s):
            raise ValueError(f"Invalid 2-byte QoS tag: {tag!r}")
        val = int(s, 16)
    t_code = (val >> 12) & 0xF
    r_code = (val >> 8) & 0xF
    f_code = (val >> 4) & 0xF
    h_code = val & 0xF
    return {
        "tag": f"{val:04X}",
        "tier_code": t_code,
        "tier": CODE_TO_TIER.get(t_code, "unknown"),
        "rank": r_code,
        "rel_flags": f_code,
        "own_lodge": bool(f_code & REL_FLAG_OWN_LODGE),
        "subordinate": bool(f_code & REL_FLAG_SUBORDINATE),
        "pinned": bool(f_code & REL_FLAG_PINNED),
        "preemptible": bool(f_code & REL_FLAG_PREEMPTIBLE),
        "hop_ttl": h_code,
    }


def decrement_hop_ttl(tag: str) -> tuple[str, int]:
    """Decrement hop_ttl nibble by 1 (floors at 0). Returns (new_tag, new_hop_ttl)."""
    d = decode_qos_tag(tag)
    new_ttl = max(0, d["hop_ttl"] - 1)
    new_tag = encode_qos_tag(d["tier_code"], d["rank"], d["rel_flags"], new_ttl)
    return new_tag, new_ttl


def pack_wire_prefix(addr: str, qos_tag: str) -> bytes:
    """Pack raw 10-byte wire prefix (8B immutable addr + 2B dynamic qos_tag) for radio/binary links."""
    r, n = parse_addr(addr)
    d = decode_qos_tag(qos_tag)
    return pack_addr_bytes(r, n) + struct.pack(">H", int(d["tag"], 16))


def unpack_wire_prefix(raw: bytes) -> tuple[str, dict[str, Any]]:
    """Unpack raw 10-byte wire prefix into (RRRRRRRR:NNNNNNNN, decoded_qos_tag)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != 10:
        raise ValueError("Wire prefix must be exactly 10 bytes (8B addr + 2B qos_tag)")
    r, n = unpack_addr_bytes(raw[:8])
    (qos_u16,) = struct.unpack(">H", raw[8:10])
    return f"{r}:{n}", decode_qos_tag(qos_u16)


# ── Hybrid Logical Clock (HLC) & Monotonic Per-Node Sequence ────────────────

def _clock_path() -> Path:
    return _swarm_dir() / "clock.json"


def _load_clock_unlocked() -> dict[str, Any]:
    default = {
        "boot_epoch": int(time.time()),
        "tx_seq": 0,
        "hlc_ms": _wall_ms(),
        "hlc_cnt": 0,
        "coord_offset_ms": 0.0,
        "offset_samples_ms": [],
    }
    clk = _read_json(_clock_path(), default)
    for k, v in default.items():
        clk.setdefault(k, v)
    return clk


def hlc_tick_and_next_seq(now_wall_ms: int | None = None) -> tuple[dict[str, Any], int, int, float]:
    """Advance local HLC and outbound monotonic tx_seq atomically."""
    def _op():
        clk = _load_clock_unlocked()
        phys = _wall_ms() if now_wall_ms is None else int(now_wall_ms)
        # Apply soft Cristian offset so HLC stays close to coordinator reference
        adj_phys = phys + int(round(float(clk.get("coord_offset_ms", 0.0))))
        prev_ms = int(clk.get("hlc_ms", 0))
        if adj_phys > prev_ms:
            clk["hlc_ms"] = adj_phys
            clk["hlc_cnt"] = 0
        else:
            clk["hlc_cnt"] = int(clk.get("hlc_cnt", 0)) + 1
        clk["tx_seq"] = int(clk.get("tx_seq", 0)) + 1
        _atomic_write_json(_clock_path(), clk)
        hlc = {"ms": clk["hlc_ms"], "cnt": clk["hlc_cnt"], "node": _local_node_id()}
        return hlc, int(clk["boot_epoch"]), int(clk["tx_seq"]), float(clk.get("coord_offset_ms", 0.0))

    return _with_lock("clock", _op)


def hlc_observe(remote_hlc: dict[str, Any] | None, now_wall_ms: int | None = None) -> dict[str, Any]:
    """Merge an inbound remote HLC tuple into the local HLC."""
    if not isinstance(remote_hlc, dict) or "ms" not in remote_hlc:
        return {}

    def _op():
        clk = _load_clock_unlocked()
        phys = (_wall_ms() if now_wall_ms is None else int(now_wall_ms)) + int(round(float(clk.get("coord_offset_ms", 0.0))))
        l_ms, l_cnt = int(clk.get("hlc_ms", 0)), int(clk.get("hlc_cnt", 0))
        r_ms, r_cnt = int(remote_hlc.get("ms", 0)), int(remote_hlc.get("cnt", 0))
        new_ms = max(phys, l_ms, r_ms)
        if new_ms == l_ms and new_ms == r_ms:
            new_cnt = max(l_cnt, r_cnt) + 1
        elif new_ms == l_ms:
            new_cnt = l_cnt + 1
        elif new_ms == r_ms:
            new_cnt = r_cnt + 1
        else:
            new_cnt = 0
        clk["hlc_ms"] = new_ms
        clk["hlc_cnt"] = new_cnt
        _atomic_write_json(_clock_path(), clk)
        return {"ms": new_ms, "cnt": new_cnt, "node": _local_node_id()}

    return _with_lock("clock", _op)


def get_clock_state() -> dict[str, Any]:
    return _with_lock("clock", _load_clock_unlocked)


# ── Monotonic RTT Ping/Pong + Cristian's Algorithm Soft Clock Offset ────────

def make_ping(target_node: str = "") -> dict[str, Any]:
    return {
        "type": "ping",
        "from_node": _local_node_id(),
        "target_node": target_node,
        "t_req_mono_ms": _mono_ms(),
        "t_req_wall_ms": _wall_ms(),
    }


def make_pong(ping_frame: dict[str, Any], proc_ms: float = 0.0) -> dict[str, Any]:
    return {
        "type": "pong",
        "from_node": _local_node_id(),
        "to_node": str(ping_frame.get("from_node") or ping_frame.get("sender") or ""),
        "t_req_mono_ms": int(ping_frame.get("t_req_mono_ms") or 0),
        "t_req_wall_ms": int(ping_frame.get("t_req_wall_ms") or 0),
        "proc_ms": round(max(0.0, float(proc_ms)), 2),
        "coord_wall_ms": _wall_ms(),
    }


def record_pong(
    pong_frame: dict[str, Any],
    *,
    now_mono_ms: int | None = None,
    now_wall_ms: int | None = None,
    is_time_reference: bool = False,
) -> dict[str, Any]:
    """Compute clock-skew-immune monotonic RTT and optional Cristian soft clock offset."""
    t_req_mono = int(pong_frame.get("t_req_mono_ms") or 0)
    proc_ms = float(pong_frame.get("proc_ms") or 0.0)
    recv_mono = _mono_ms() if now_mono_ms is None else int(now_mono_ms)
    recv_wall = _wall_ms() if now_wall_ms is None else int(now_wall_ms)

    raw_rtt = max(0.1, float(recv_mono - t_req_mono) - proc_ms) if t_req_mono > 0 else 0.0
    peer_id = str(pong_frame.get("from_node") or pong_frame.get("sender") or "")

    offset_est = None
    coord_wall = int(pong_frame.get("coord_wall_ms") or 0)
    if is_time_reference and coord_wall > 0 and raw_rtt >= 0:
        # Cristian's Algorithm: offset = T_server - (T_local_recv - RTT/2)
        sample_offset = float(coord_wall) - (float(recv_wall) - (raw_rtt / 2.0))

        def _upd_clk():
            clk = _load_clock_unlocked()
            samples = [float(x) for x in clk.get("offset_samples_ms", [])]
            samples.append(sample_offset)
            samples = samples[-5:]
            med = round(float(statistics.median(samples)), 2)
            clk["offset_samples_ms"] = samples
            clk["coord_offset_ms"] = med
            _atomic_write_json(_clock_path(), clk)
            return med

        offset_est = _with_lock("clock", _upd_clk)

    peer_ewma = None
    if peer_id and NODE_ID_RE.match(peer_id) and raw_rtt > 0:
        peer_ewma = update_peer_rtt(peer_id, raw_rtt)

    return {
        "peer_id": peer_id,
        "rtt_ms": round(raw_rtt, 2),
        "ewma_rtt_ms": peer_ewma,
        "coord_offset_ms": offset_est,
    }


# ── HMAC-SHA256 Signing (Topic+Cluster Bound) + 64-bit Sliding Replay Window ─

def _canonical_payload(frame: dict[str, Any]) -> bytes:
    body = {k: v for k, v in frame.items() if k != "hmac"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_frame(
    payload: dict[str, Any],
    psk: str | None = None,
    sender: str | None = None,
    *,
    topic: str = "",
    cluster_id: str = "",
    ring_id: str = "",
    addr: str = "",
    qos_tag: str = "",
) -> dict[str, Any]:
    rid = (ring_id or str(payload.get("ring_id") or "")).strip().upper()
    key = psk if psk is not None else get_ring_psk(rid)
    if not key:
        raise ValueError("SWARM_CLUSTER_PSK / ring PSK is not configured (fail-closed)")
    hlc, boot_epoch, seq, offset_ms = hlc_tick_and_next_seq()
    frame = dict(payload)
    frame.setdefault("sender", sender or _local_node_id())
    frame.setdefault("ts", int(time.time() + round(offset_ms / 1000.0)))
    frame.setdefault("nonce", secrets.token_hex(12))
    frame["boot_epoch"] = boot_epoch
    frame["seq"] = seq
    frame["hlc"] = hlc
    if topic:
        frame["_topic"] = topic
    if cluster_id:
        frame["_cluster_id"] = cluster_id
    if rid:
        if not RING_ID_RE.match(rid):
            raise ValueError(f"Invalid ring_id: {rid!r}")
        frame["ring_id"] = rid
    if addr:
        r_part, n_part = parse_addr(addr)
        frame["addr"] = f"{r_part}:{n_part}"
        if not rid:
            frame["ring_id"] = r_part
    if qos_tag:
        frame["qos_tag"] = decode_qos_tag(qos_tag)["tag"]
    sig = hmac.new(key.encode("utf-8"), _canonical_payload(frame), hashlib.sha256).hexdigest()
    frame["hmac"] = sig
    return frame


def _replay_path() -> Path:
    return _swarm_dir() / "replay_window.json"


def _check_sliding_replay(sender: str, boot_epoch: int, seq: int) -> tuple[bool, str]:
    """Per-peer (boot_epoch, seq) 64-bit sliding bitmap replay guard (WireGuard pattern)."""
    if seq <= 0:
        return False, "invalid_seq"

    def _op() -> tuple[bool, str]:
        doc = _read_json(_replay_path(), {"peers": {}})
        peers = doc.setdefault("peers", {})
        rec = peers.get(sender)
        if not rec or int(boot_epoch) > int(rec.get("boot_epoch", 0)):
            # New peer or peer rebooted with strictly higher boot_epoch
            peers[sender] = {"boot_epoch": int(boot_epoch), "max_seq": int(seq), "bitmap": 1}
            if len(peers) > 256:
                # Bound replay tracker memory
                oldest = sorted(peers.items(), key=lambda kv: int(kv[1].get("boot_epoch", 0)))[0][0]
                peers.pop(oldest, None)
            _atomic_write_json(_replay_path(), doc)
            return True, "ok"

        if int(boot_epoch) < int(rec.get("boot_epoch", 0)):
            return False, "stale_boot_epoch"

        max_seq = int(rec.get("max_seq", 0))
        bitmap = int(rec.get("bitmap", 0))
        if seq > max_seq:
            shift = seq - max_seq
            if shift >= SLIDING_WINDOW_BITS:
                bitmap = 1
            else:
                bitmap = ((bitmap << shift) | 1) & ((1 << SLIDING_WINDOW_BITS) - 1)
            rec["max_seq"] = seq
            rec["bitmap"] = bitmap
            _atomic_write_json(_replay_path(), doc)
            return True, "ok"

        diff = max_seq - seq
        if diff >= SLIDING_WINDOW_BITS:
            return False, "seq_too_old"
        mask = 1 << diff
        if bitmap & mask:
            return False, "replay_seq"
        rec["bitmap"] = bitmap | mask
        _atomic_write_json(_replay_path(), doc)
        return True, "ok"

    return _with_lock("replay", _op)


def _nonce_cache_path() -> Path:
    return _swarm_dir() / "seen_nonces.json"


def verify_frame(
    frame: dict[str, Any],
    psk: str | None = None,
    *,
    now: float | None = None,
    check_replay: bool = True,
    window_sec: int = REPLAY_WINDOW_SEC,
    expected_topic: str = "",
    expected_cluster_id: str = "",
    expected_ring_id: str = "",
    enforce_hop_ttl: bool = True,
) -> tuple[bool, str]:
    if not isinstance(frame, dict):
        return False, "invalid_frame"
    frame_ring = str(frame.get("ring_id") or "").strip().upper()
    exp_ring = (expected_ring_id or "").strip().upper()
    if exp_ring and frame_ring != exp_ring:
        return False, "ring_id_mismatch"
    key = psk if psk is not None else get_ring_psk(exp_ring or frame_ring)
    if not key:
        return False, "missing_psk"
    got_sig = str(frame.get("hmac") or "")
    if not got_sig:
        return False, "missing_hmac"
    try:
        ts = int(frame.get("ts"))
    except (TypeError, ValueError):
        return False, "missing_ts"
    nonce = str(frame.get("nonce") or "")
    if not nonce or len(nonce) < 8:
        return False, "missing_nonce"

    # Topic, cluster, and ring binding guards against cross-topic / cross-ring replay
    if expected_topic:
        ft = str(frame.get("_topic") or "")
        if ft != expected_topic:
            return False, "topic_mismatch"
    if expected_cluster_id:
        fc = str(frame.get("_cluster_id") or "")
        if fc != expected_cluster_id:
            return False, "cluster_mismatch"
    if exp_ring:
        if frame_ring != exp_ring:
            return False, "ring_id_mismatch"

    # Validate 8-byte address & 2-byte QoS tag + cycle-prevention hop_ttl > 0
    if "addr" in frame and frame["addr"]:
        try:
            addr_ring, _addr_node = parse_addr(str(frame["addr"]))
        except ValueError:
            return False, "invalid_addr"
        if frame_ring and addr_ring != frame_ring:
            return False, "addr_ring_mismatch"
    if "qos_tag" in frame and frame["qos_tag"]:
        try:
            qos = decode_qos_tag(str(frame["qos_tag"]))
        except ValueError:
            return False, "invalid_qos_tag"
        if enforce_hop_ttl and qos["hop_ttl"] == 0:
            return False, "hop_ttl_exhausted"

    expected = hmac.new(key.encode("utf-8"), _canonical_payload(frame), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(got_sig, expected):
        return False, "bad_hmac"

    # Advance local HLC if remote HLC present
    if isinstance(frame.get("hlc"), dict):
        hlc_observe(frame["hlc"])

    has_seq = "boot_epoch" in frame and "seq" in frame
    if now is None:
        clk = get_clock_state()
        now_ts = int(time.time() + round(float(clk.get("coord_offset_ms", 0.0)) / 1000.0))
    else:
        now_ts = int(now)

    # Timestamp window check (always enforced when now is explicitly passed or legacy frame;
    # for seq-bearing frames, allow wider soft window if clock offset hasn't converged yet)
    if abs(now_ts - ts) > window_sec:
        return False, "timestamp_out_of_window"

    if check_replay:
        if has_seq:
            sender = str(frame.get("sender") or "unknown")
            ok_seq, seq_reason = _check_sliding_replay(sender, int(frame["boot_epoch"]), int(frame["seq"]))
            if not ok_seq:
                return False, seq_reason
            return True, "ok"

        def _record_nonce() -> tuple[bool, str]:
            np = _nonce_cache_path()
            data = _read_json(np, {"nonces": []})
            items = data.get("nonces", [])
            cutoff = now_ts - (window_sec * 2)
            pruned = [x for x in items if isinstance(x, list) and len(x) == 2 and int(x[1]) >= cutoff]
            seen = {x[0] for x in pruned}
            if nonce in seen:
                return False, "replay_nonce"
            pruned.append([nonce, ts])
            if len(pruned) > NONCE_RING_MAX:
                pruned = pruned[-NONCE_RING_MAX:]
            _atomic_write_json(np, {"nonces": pruned})
            return True, "ok"

        return _with_lock("nonces", _record_nonce)

    return True, "ok"


# ── Swarm State (flock-protected) & Invite Bundles ──────────────────────────

def _state_path() -> Path:
    return _swarm_dir() / "state.json"


def _peers_path() -> Path:
    return _swarm_dir() / "peers.json"


def _recruit_path() -> Path:
    return _swarm_dir() / "recruit_state.json"


def _tier_quotas() -> dict[str, int]:
    raw = os.environ.get("SWARM_TIER_QUOTAS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                out = dict(DEFAULT_TIER_QUOTAS)
                for k, v in parsed.items():
                    if k in VALID_COMPUTE_CLASSES:
                        out[k] = max(1, int(v))
                return out
        except Exception:
            pass
    return dict(DEFAULT_TIER_QUOTAS)


def _default_own_ring(node_id: str, node_fp: str, cluster_id: str = "", broker: str = "", tls_mode: str = "none", tls: dict[str, Any] | None = None) -> dict[str, Any]:
    tls = tls or {}
    slug = cluster_id or f"{node_id}-lodge"
    rid = derive_ring_id(node_fp, slug) if cluster_id else ""
    return {
        "ring_id": rid,
        "slug": slug if cluster_id else "",
        "broker_url": broker,
        "tls_mode": tls_mode,
        "ca_file": str(tls.get("ca_file") or ""),
        "cert_file": str(tls.get("cert_file") or ""),
        "key_file": str(tls.get("key_file") or ""),
        "psk_key_ref": f"SWARM_RING_PSK_{rid}" if rid else "",
        "tier_quotas": _tier_quotas(),
        "peers": {},
    }


def _load_swarm_state_unlocked() -> dict[str, Any]:
    nid = _local_node_id()
    nfp = local_node_addr_fp(nid)
    default = {
        "schema_version": 3,
        "node_id": nid,
        "node_addr_fp": nfp,
        "role": "solo",  # solo | coordinator | member | standby
        "cluster_id": "",
        "coordinator_id": "",
        "broker": os.environ.get("MQTT_BROKER", ""),
        "transport": "hybrid",
        "tls_mode": "none",
        "tls": {"ca_file": "", "cert_file": "", "key_file": ""},
        "recruit_policy": "ask_operator",
        "peer_tool_trust": "full_trust",  # full_trust (default: all tools) | ops_only | reputation_gated
        "tier_quotas": _tier_quotas(),
        "joined_at": 0,
        "standby_reason": "",
        "psk_configured": bool(read_secret("SWARM_CLUSTER_PSK")),
        "own_ring": _default_own_ring(nid, nfp),
        "memberships_max": MEMBERSHIPS_MAX,
        "memberships": [],
    }
    st = _read_json(_state_path(), default)
    for k, v in default.items():
        st.setdefault(k, v)
    st["node_id"] = nid
    # Always prefer live cert-backed fingerprint so state.json stays bit-identical with SAN URI!
    if (_george_dir() / "certs" / "swarm" / "nodes" / f"{nid}.crt").is_file():
        st["node_addr_fp"] = nfp
    else:
        st["node_addr_fp"] = str(st.get("node_addr_fp") or nfp).upper()
    if not NODE_FP_RE.match(st["node_addr_fp"]):
        st["node_addr_fp"] = nfp

    # Seamless schema v2 -> v3 auto-migration (in-memory + persisted on next save)
    if int(st.get("schema_version") or 2) < 3:
        st["schema_version"] = 3
        cid = str(st.get("cluster_id") or "")
        brk = str(st.get("broker") or "")
        tmode = str(st.get("tls_mode") or "none")
        tls = st.get("tls") or {}
        if st.get("role") == "coordinator" and cid and not (st.get("own_ring") or {}).get("ring_id"):
            st["own_ring"] = _default_own_ring(nid, st["node_addr_fp"], cid, brk, tmode, tls)
        elif st.get("role") == "member" and cid and not st.get("memberships"):
            coord = str(st.get("coordinator_id") or "coordinator")
            rid = derive_ring_id(derive_node_id_hex(coord), cid)
            st["memberships"] = [{
                "ring_id": rid,
                "slug": cid,
                "master_node": coord,
                "broker_url": brk,
                "tls_mode": tmode,
                "ca_file": str(tls.get("ca_file") or ""),
                "cert_file": str(tls.get("cert_file") or ""),
                "key_file": str(tls.get("key_file") or ""),
                "psk_key_ref": f"SWARM_RING_PSK_{rid}",
                "assigned_rank": 2,
                "pinned": False,
                "joined_at": int(st.get("joined_at") or time.time()),
                "last_activity_at": int(time.time()),
            }]

    st.setdefault("own_ring", _default_own_ring(nid, st["node_addr_fp"]))
    st["memberships_max"] = int(st.get("memberships_max") or MEMBERSHIPS_MAX)
    if not isinstance(st.get("memberships"), list):
        st["memberships"] = []
    own_rid = str((st.get("own_ring") or {}).get("ring_id") or "")
    st["psk_configured"] = bool(read_secret("SWARM_CLUSTER_PSK") or (own_rid and read_secret(f"SWARM_RING_PSK_{own_rid}")))
    return st


def load_swarm_state() -> dict[str, Any]:
    return _with_lock("state", _load_swarm_state_unlocked)


def _save_swarm_state_unlocked(st: dict[str, Any]) -> dict[str, Any]:
    clean = dict(st)
    clean.pop("psk", None)
    clean["schema_version"] = 3
    own_rid = str((clean.get("own_ring") or {}).get("ring_id") or "")
    clean["psk_configured"] = bool(read_secret("SWARM_CLUSTER_PSK") or (own_rid and read_secret(f"SWARM_RING_PSK_{own_rid}")))
    _atomic_write_json(_state_path(), clean)
    return clean


def save_swarm_state(st: dict[str, Any]) -> dict[str, Any]:
    return _with_lock("state", lambda: _save_swarm_state_unlocked(st))


def host_swarm(
    cluster_id: str,
    broker: str,
    transport: str = "hybrid",
    tls_mode: str = "none",
    recruit_policy: str = "ask_operator",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
    ring_id: str = "",
) -> dict[str, Any]:
    if not CLUSTER_ID_RE.match(cluster_id):
        raise ValueError("Invalid cluster_id")
    if transport not in VALID_TRANSPORTS:
        raise ValueError(f"Invalid transport: {transport}")
    if tls_mode not in VALID_TLS_MODES:
        raise ValueError(f"Invalid tls_mode: {tls_mode}")
    if recruit_policy not in VALID_RECRUIT_POLICIES:
        raise ValueError(f"Invalid recruit_policy: {recruit_policy}")
    psk = get_or_create_psk()

    def _op():
        st = _load_swarm_state_unlocked()
        nid = _local_node_id()
        nfp = str(st.get("node_addr_fp") or local_node_addr_fp(nid)).upper()
        rid = ring_id.strip().upper() if ring_id and RING_ID_RE.match(ring_id.strip()) else derive_ring_id(nfp, cluster_id)
        psk_ref = save_ring_psk(rid, psk)
        prev_peers = dict((st.get("own_ring") or {}).get("peers") or {})
        st.update({
            "role": "coordinator",
            "cluster_id": cluster_id,
            "coordinator_id": nid,
            "broker": broker.strip(),
            "transport": transport,
            "tls_mode": tls_mode,
            "tls": {"ca_file": ca_file, "cert_file": cert_file, "key_file": key_file},
            "recruit_policy": recruit_policy,
            "joined_at": int(time.time()),
            "standby_reason": "",
            "own_ring": {
                "ring_id": rid,
                "slug": cluster_id,
                "broker_url": broker.strip(),
                "tls_mode": tls_mode,
                "ca_file": ca_file,
                "cert_file": cert_file,
                "key_file": key_file,
                "psk_key_ref": psk_ref,
                "tier_quotas": _tier_quotas(),
                "peers": prev_peers,
            },
        })
        return _save_swarm_state_unlocked(st)

    return _with_lock("state", _op)


def init_own_ring(
    slug: str,
    broker_url: str,
    *,
    tls_mode: str = "mtls",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
    ring_id: str = "",
    psk: str = "",
    transport: str = "hybrid",
    recruit_policy: str = "ask_operator",
) -> dict[str, Any]:
    """Initialize or update this node's Own Master Ring (Rank 1) without disturbing foreign memberships."""
    if not CLUSTER_ID_RE.match(slug):
        raise ValueError("Invalid ring slug")
    if tls_mode not in VALID_TLS_MODES:
        raise ValueError(f"Invalid tls_mode: {tls_mode}")
    if psk:
        save_secret("SWARM_CLUSTER_PSK", psk)
    st = host_swarm(
        cluster_id=slug,
        broker=broker_url,
        transport=transport,
        tls_mode=tls_mode,
        recruit_policy=recruit_policy,
        ca_file=ca_file,
        cert_file=cert_file,
        key_file=key_file,
        ring_id=ring_id,
    )
    return st["own_ring"]


def add_membership(
    *,
    ring_id: str,
    slug: str,
    broker_url: str,
    master_node: str = "",
    tls_mode: str = "mtls",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
    psk: str = "",
    assigned_rank: int = 2,
    pinned: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Add or update a Foreign Ring Membership (bounded at K=8, evicting lowest-activity unpinned ring)."""
    rid = (ring_id or "").strip().upper()
    if not RING_ID_RE.match(rid):
        raise ValueError(f"Invalid ring_id: {ring_id!r}")
    if slug and not CLUSTER_ID_RE.match(slug):
        raise ValueError(f"Invalid slug: {slug!r}")
    if not broker_url.strip():
        raise ValueError("broker_url is required")
    if tls_mode not in VALID_TLS_MODES:
        tls_mode = "mtls"
    now_ts = int(time.time()) if now is None else int(now)
    psk_ref = f"SWARM_RING_PSK_{rid}"
    if psk:
        psk_ref = save_ring_psk(rid, psk)

    def _op() -> dict[str, Any]:
        st = _load_swarm_state_unlocked()
        if str((st.get("own_ring") or {}).get("ring_id") or "").upper() == rid:
            raise ValueError(f"ring_id {rid} is already this node's own_ring")
        mems: list[dict[str, Any]] = list(st.get("memberships") or [])
        cap = int(st.get("memberships_max") or MEMBERSHIPS_MAX)
        evicted_ring = None

        existing = next((m for m in mems if str(m.get("ring_id", "")).upper() == rid), None)
        entry = {
            "ring_id": rid,
            "slug": slug or (existing.get("slug") if existing else f"ring-{rid.lower()}"),
            "master_node": master_node or (existing.get("master_node") if existing else ""),
            "broker_url": broker_url.strip(),
            "tls_mode": tls_mode,
            "ca_file": ca_file or (existing.get("ca_file") if existing else ""),
            "cert_file": cert_file or (existing.get("cert_file") if existing else ""),
            "key_file": key_file or (existing.get("key_file") if existing else ""),
            "psk_key_ref": psk_ref,
            "assigned_rank": max(2, min(15, int(assigned_rank))),
            "pinned": bool(pinned) if existing is None else bool(pinned or existing.get("pinned", False)),
            "joined_at": int(existing.get("joined_at", now_ts)) if existing else now_ts,
            "last_activity_at": now_ts,
        }
        if existing is not None:
            mems = [entry if str(m.get("ring_id", "")).upper() == rid else m for m in mems]
        else:
            if len(mems) >= cap:
                unpinned = [m for m in mems if not m.get("pinned")]
                if not unpinned:
                    raise ValueError(f"Foreign memberships buffer full ({cap}/{cap}) and all rings are pinned")
                unpinned.sort(key=lambda m: (int(m.get("last_activity_at", 0)), int(m.get("joined_at", 0))))
                victim = unpinned[0]
                evicted_ring = victim["ring_id"]
                mems = [m for m in mems if m.get("ring_id") != evicted_ring]
            mems.append(entry)

        st["memberships"] = mems
        _save_swarm_state_unlocked(st)
        return {"membership": entry, "evicted_ring_id": evicted_ring, "total_memberships": len(mems)}

    return _with_lock("state", _op)


def remove_membership(ring_id: str) -> dict[str, Any]:
    rid = (ring_id or "").strip().upper()

    def _op() -> dict[str, Any]:
        st = _load_swarm_state_unlocked()
        before = len(st.get("memberships") or [])
        st["memberships"] = [m for m in (st.get("memberships") or []) if str(m.get("ring_id", "")).upper() != rid]
        removed = len(st["memberships"]) < before
        _save_swarm_state_unlocked(st)
        return {"removed": removed, "ring_id": rid, "total_memberships": len(st["memberships"])}

    return _with_lock("state", _op)


def find_ring(ring_id: str) -> tuple[str | None, dict[str, Any] | None]:
    rid = (ring_id or "").strip().upper()
    if not rid:
        return None, None
    st = load_swarm_state()
    own = st.get("own_ring") or {}
    if str(own.get("ring_id") or "").upper() == rid:
        return "own_ring", own
    for m in st.get("memberships") or []:
        if str(m.get("ring_id") or "").upper() == rid:
            return "membership", m
    return None, None


def list_rings() -> dict[str, Any]:
    st = load_swarm_state()
    own = dict(st.get("own_ring") or {})
    own_rid = str(own.get("ring_id") or "")
    nfp = str(st.get("node_addr_fp") or local_node_addr_fp(st["node_id"]))
    own["self_addr"] = format_addr(own_rid, nfp) if RING_ID_RE.match(own_rid) else ""
    own["self_rank"] = 1 if own_rid else 0
    mems = []
    for m in st.get("memberships") or []:
        mc = dict(m)
        mrid = str(mc.get("ring_id") or "")
        mc["self_addr"] = format_addr(mrid, nfp) if RING_ID_RE.match(mrid) else ""
        mems.append(mc)
    return {
        "node_id": st["node_id"],
        "node_addr_fp": nfp,
        "own_ring": own,
        "memberships_max": int(st.get("memberships_max") or MEMBERSHIPS_MAX),
        "memberships": mems,
    }


def create_invite_bundle(
    ttl_sec: int = 900,
    advertise_broker: str = "",
    *,
    for_node: str = "",
    enroll_url: str = "",
    include_enroll_token: bool = False,
) -> dict[str, Any]:
    st = load_swarm_state()
    own = st.get("own_ring") or {}
    slug = own.get("slug") or st.get("cluster_id") or ""
    if not slug:
        raise ValueError("Node is not hosting or joined to a swarm cluster")
    own_rid = str(own.get("ring_id") or "")
    if not own_rid:
        own_rid = derive_ring_id(str(st.get("node_addr_fp") or local_node_addr_fp(st["node_id"])), slug)
    psk = get_or_create_ring_psk(own_rid)
    now_ts = int(time.time())
    eff_ttl = max(30, min(int(ttl_sec), 86400))
    broker_val = (advertise_broker or own.get("broker_url") or st.get("broker") or "").strip()
    bundle: dict[str, Any] = {
        "v": 2 if (include_enroll_token or enroll_url or for_node) else 1,
        "cluster_id": slug,
        "ring_id": own_rid,
        "ring_slug": slug,
        "coordinator_id": st.get("coordinator_id") or st["node_id"],
        "broker": broker_val,
        "broker_url": broker_val,
        "transport": st.get("transport", "hybrid"),
        "tls_mode": own.get("tls_mode") or st.get("tls_mode", "none"),
        "psk": psk,
        "issued_at": now_ts,
        "expires_at": now_ts + eff_ttl,
    }
    if enroll_url:
        bundle["enroll_url"] = enroll_url.strip()
    if for_node:
        bundle["for_node"] = for_node.strip()

    # If Swarm CA is initialized and enrollment token requested (or mtls active), mint one-time CSR token
    ca_crt = _george_dir() / "certs" / "swarm" / "ca" / "ca.crt"
    if ca_crt.is_file() and (include_enroll_token or enroll_url or for_node or bundle["tls_mode"] == "mtls"):
        try:
            sys.path.insert(0, str(_lodge_dir() / "lib" / "agents"))
            import swarm_ca  # noqa: E402
            tok_info = swarm_ca.mint_enroll_token(
                ring_id=own_rid,
                ring_slug=slug,
                for_node=for_node.strip(),
                ttl_sec=eff_ttl,
            )
            bundle["ca_sha256_pin"] = tok_info.get("ca_sha256_pin", "")
            bundle["one_time_token"] = tok_info.get("one_time_token", "")
        except Exception:
            pass

    raw = json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode("utf-8")
    token = "lodge-swarm-v1:" + base64.urlsafe_b64encode(raw).decode("ascii")
    out: dict[str, Any] = {
        "invite_token": token,
        "cluster_id": bundle["cluster_id"],
        "ring_id": own_rid,
        "ring_slug": slug,
        "coordinator_id": bundle["coordinator_id"],
        "broker": bundle["broker"],
        "transport": bundle["transport"],
        "tls_mode": bundle["tls_mode"],
        "expires_at": bundle["expires_at"],
    }
    if bundle.get("enroll_url"):
        out["enroll_url"] = bundle["enroll_url"]
    if bundle.get("ca_sha256_pin"):
        out["ca_sha256_pin"] = bundle["ca_sha256_pin"]
    if bundle.get("for_node"):
        out["for_node"] = bundle["for_node"]
    return out


def parse_invite_bundle(token: str) -> dict[str, Any]:
    s = token.strip()
    if s.startswith("lodge-swarm-v1:"):
        b64 = s.split(":", 1)[1]
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
    else:
        data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("Invalid invite bundle")
    if not data.get("cluster_id") and data.get("ring_slug"):
        data["cluster_id"] = data["ring_slug"]
    if not data.get("broker") and data.get("broker_url"):
        data["broker"] = data["broker_url"]
    for req in ("cluster_id", "broker", "psk"):
        if not data.get(req):
            raise ValueError(f"Invite bundle missing {req}")
    exp = int(data.get("expires_at") or 0)
    if exp and int(time.time()) > exp:
        raise ValueError("Invite bundle expired")
    if not CLUSTER_ID_RE.match(str(data["cluster_id"])):
        raise ValueError("Invalid cluster_id in invite")
    return data


def join_swarm(
    *,
    invite_token: str = "",
    cluster_id: str = "",
    broker: str = "",
    psk: str = "",
    coordinator_id: str = "",
    transport: str = "hybrid",
    tls_mode: str = "none",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
    ring_id: str = "",
    as_foreign_membership: bool = False,
) -> dict[str, Any]:
    bundle: dict[str, Any] = {}
    if invite_token:
        bundle = parse_invite_bundle(invite_token)
        cluster_id = str(bundle["cluster_id"])
        broker = str(bundle["broker"])
        psk = str(bundle["psk"])
        coordinator_id = str(bundle.get("coordinator_id") or coordinator_id)
        transport = str(bundle.get("transport") or transport)
        tls_mode = str(bundle.get("tls_mode") or tls_mode)
        ring_id = str(bundle.get("ring_id") or ring_id)
    if not cluster_id or not CLUSTER_ID_RE.match(cluster_id):
        raise ValueError("Valid cluster_id required")
    if not broker:
        raise ValueError("Broker address required")

    rid = ring_id.strip().upper() if ring_id and RING_ID_RE.match(ring_id.strip()) else derive_ring_id(
        derive_node_id_hex(coordinator_id or "coordinator"), cluster_id
    )

    if psk:
        save_ring_psk(rid, psk)
        # Only overwrite legacy global SWARM_CLUSTER_PSK when not preserving an existing own_ring
        cur_st = load_swarm_state()
        has_own = cur_st.get("role") == "coordinator" and bool((cur_st.get("own_ring") or {}).get("ring_id"))
        if not (as_foreign_membership or has_own):
            save_secret("SWARM_CLUSTER_PSK", psk)
    elif not get_ring_psk(rid):
        raise ValueError("SWARM_CLUSTER_PSK / ring PSK required to join swarm")

    # If invite carries CSR enroll_url + one_time_token and certs not supplied yet, enroll automatically!
    if bundle.get("enroll_url") and bundle.get("one_time_token") and not (cert_file and key_file):
        sys.path.insert(0, str(_lodge_dir() / "lib" / "agents"))
        import swarm_ca  # noqa: E402
        enrolled = swarm_ca.enroll_remote(
            enroll_url=str(bundle["enroll_url"]),
            one_time_token=str(bundle["one_time_token"]),
            ring_id=rid,
            node_id=_local_node_id(),
            ca_sha256_pin=str(bundle.get("ca_sha256_pin") or ""),
            compute_class=os.environ.get("LODGE_COMPUTE_CLASS", "full_compute"),
        )
        ca_file = enrolled["ca_file"]
        cert_file = enrolled["cert_file"]
        key_file = enrolled["key_file"]
        tls_mode = "mtls"
    elif tls_mode == "mtls" and not (cert_file and key_file):
        # Symmetric dual-ring relay: reuse existing mTLS certs for the same broker so both rings
        # multiplex onto ONE TLS 1.3 connection automatically!
        cur_st = load_swarm_state()
        candidates = []
        own_r = cur_st.get("own_ring") or {}
        if own_r.get("broker_url"):
            candidates.append(own_r)
        candidates.extend(cur_st.get("memberships") or [])
        brk_clean = broker.strip()
        for cand in candidates:
            if str(cand.get("broker_url") or "").strip() == brk_clean and cand.get("cert_file") and cand.get("key_file"):
                ca_file = ca_file or str(cand.get("ca_file") or "")
                cert_file = str(cand.get("cert_file") or "")
                key_file = str(cand.get("key_file") or "")
                break

    # Record membership in bounded memberships[K=8] buffer
    add_membership(
        ring_id=rid,
        slug=cluster_id,
        broker_url=broker.strip(),
        master_node=coordinator_id,
        tls_mode=tls_mode if tls_mode in VALID_TLS_MODES else "none",
        ca_file=ca_file,
        cert_file=cert_file,
        key_file=key_file,
        psk=psk,
        assigned_rank=2,
    )

    def _op():
        st = _load_swarm_state_unlocked()
        # If this node already hosts its own_ring and joined symmetrically, keep role=coordinator!
        keep_coordinator = as_foreign_membership or (
            st.get("role") == "coordinator" and bool((st.get("own_ring") or {}).get("ring_id"))
        )
        if not keep_coordinator:
            st.update({
                "role": "member",
                "cluster_id": cluster_id,
                "coordinator_id": coordinator_id or st.get("coordinator_id") or "",
                "broker": broker.strip(),
                "transport": transport if transport in VALID_TRANSPORTS else "hybrid",
                "tls_mode": tls_mode if tls_mode in VALID_TLS_MODES else "none",
                "tls": {"ca_file": ca_file, "cert_file": cert_file, "key_file": key_file},
                "joined_at": int(time.time()),
                "standby_reason": "",
            })
        return _save_swarm_state_unlocked(st)

    return _with_lock("state", _op)


def set_peer_tool_trust(policy: str) -> dict[str, Any]:
    """Set cluster-wide peer node tool trust policy and sync SWARM_PEER_TOOL_TRUST to lodge.conf."""
    pol = (policy or "").strip()
    if pol not in VALID_PEER_TOOL_TRUST:
        raise ValueError(f"Invalid peer_tool_trust policy: {pol} (expected full_trust, ops_only, or reputation_gated)")

    def _op():
        st = _load_swarm_state_unlocked()
        st["peer_tool_trust"] = pol
        saved = _save_swarm_state_unlocked(st)
        # Write-through sync to lodge.conf so Discord Bridge, CLI, and MQTT read the exact same setting
        cfg_dir = _george_dir() / "configs"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg = cfg_dir / "lodge.conf"
        lines: list[str] = []
        if cfg.is_file():
            lines = cfg.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[str] = []
        updated = False
        for ln in lines:
            if ln.strip().startswith("SWARM_PEER_TOOL_TRUST="):
                out.append(f"SWARM_PEER_TOOL_TRUST={pol}")
                updated = True
            else:
                out.append(ln)
        if not updated:
            out.append(f"SWARM_PEER_TOOL_TRUST={pol}")
        fd, tmp = tempfile.mkstemp(prefix=".lodge.conf.", dir=str(cfg_dir))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, cfg)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return saved

    return _with_lock("state", _op)


def set_standby(reason: str = "operator") -> dict[str, Any]:
    def _op():
        st = _load_swarm_state_unlocked()
        if st["role"] == "solo":
            return st
        st["prev_role"] = st["role"]
        st["role"] = "standby"
        st["standby_reason"] = reason
        return _save_swarm_state_unlocked(st)

    return _with_lock("state", _op)


def clear_standby() -> dict[str, Any]:
    def _op():
        st = _load_swarm_state_unlocked()
        if st["role"] == "standby":
            st["role"] = st.pop("prev_role", "member") or "member"
            st["standby_reason"] = ""
        return _save_swarm_state_unlocked(st)

    return _with_lock("state", _op)


def leave_swarm() -> dict[str, Any]:
    peers = list_peers()
    for peer in peers:
        _sync_peer_endpoints(peer["node_id"], "evict", [])
    _with_lock("peers", lambda: _atomic_write_json(_peers_path(), {"peers": {}}))

    def _op():
        st = _load_swarm_state_unlocked()
        st.update({"role": "solo", "cluster_id": "", "coordinator_id": "", "standby_reason": ""})
        st.pop("prev_role", None)
        return _save_swarm_state_unlocked(st)

    return _with_lock("state", _op)


# ── Tiered Class-Quota Peer Registry + EWMA RTT Latency Eviction ────────────

def _endpoints_store_path() -> Path:
    return _lodge_dir() / "lib" / "core" / "endpoints_store.py"


def _sync_peer_endpoints(peer_node: str, action: str, endpoints: list[dict[str, Any]] | None = None) -> None:
    store = _endpoints_store_path()
    if not store.is_file():
        return
    env = dict(os.environ)
    env["GEORGE_DIR"] = str(_george_dir())
    if action == "register":
        payload = json.dumps(endpoints or [])
        subprocess.run(
            [sys.executable, str(store), "peer-register", peer_node, "--json", payload],
            env=env, capture_output=True, text=True, check=False,
        )
    elif action == "evict":
        subprocess.run(
            [sys.executable, str(store), "peer-evict", peer_node],
            env=env, capture_output=True, text=True, check=False,
        )
    elif action in ("standby", "resume"):
        cmd = [sys.executable, str(store), "peer-standby", peer_node]
        if action == "standby":
            cmd.append("--on")
        subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def _peer_eviction_score(p: dict[str, Any]) -> float:
    rtt = float(p.get("ewma_rtt_ms") if p.get("ewma_rtt_ms") is not None else 500.0)
    to_rate = float(p.get("timeout_rate") or 0.0)
    return rtt * (1.0 + 2.0 * max(0.0, min(1.0, to_rate)))


def update_peer_rtt(node_id: str, rtt_ms: float, timed_out: bool = False) -> float | None:
    def _op() -> float | None:
        reg = _read_json(_peers_path(), {"peers": {}})
        p = reg.get("peers", {}).get(node_id)
        if not p:
            return None
        prev = p.get("ewma_rtt_ms")
        ewma = round(rtt_ms if prev is None else (0.25 * rtt_ms + 0.75 * float(prev)), 2)
        p["ewma_rtt_ms"] = ewma
        p["last_rtt_ms"] = round(rtt_ms, 2)
        prev_to = float(p.get("timeout_rate") or 0.0)
        p["timeout_rate"] = round((0.25 * (1.0 if timed_out else 0.0)) + 0.75 * prev_to, 3)
        p["last_seen"] = int(time.time())
        _atomic_write_json(_peers_path(), reg)
        return ewma

    return _with_lock("peers", _op)


def upsert_peer(peer_data: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    node_id = str(peer_data.get("node_id") or "").strip()
    if not NODE_ID_RE.match(node_id):
        raise ValueError("Invalid peer node_id")
    now_ts = int(time.time()) if now is None else int(now)

    def _op() -> dict[str, Any]:
        reg = _read_json(_peers_path(), {"peers": {}})
        peers = reg.setdefault("peers", {})
        quotas = _tier_quotas()
        prev = peers.get(node_id, {})
        cclass = str(peer_data.get("compute_class") or prev.get("compute_class") or "full_compute")
        if cclass not in VALID_COMPUTE_CLASSES:
            cclass = "full_compute"
        pinned = bool(peer_data.get("pinned", prev.get("pinned", False)))
        new_rtt = peer_data.get("ewma_rtt_ms", prev.get("ewma_rtt_ms"))
        evicted_node = None

        # Tiered class-quota enforcement + latency eviction with hysteresis when adding a new peer
        if node_id not in peers and not pinned:
            bucket = [p for p in peers.values() if p.get("compute_class") == cclass]
            cap = int(quotas.get(cclass, 4))
            if len(bucket) >= cap:
                # Eligible victims: same class, not pinned, dwell >= MIN_PEER_DWELL_SEC
                eligible = [
                    p for p in bucket
                    if not p.get("pinned") and (now_ts - int(p.get("joined_at", 0))) >= MIN_PEER_DWELL_SEC
                ]
                if not eligible:
                    return {
                        "accepted": False,
                        "reason": "tier_quota_full_dwell_protected",
                        "compute_class": cclass,
                        "quota": cap,
                    }
                # Pick worst-latency peer
                eligible.sort(key=_peer_eviction_score, reverse=True)
                worst = eligible[0]
                worst_score = _peer_eviction_score(worst)
                cand_score = float(new_rtt) if new_rtt is not None else 500.0
                # Hysteresis check: newcomer must beat worst by >=20% OR >=15ms
                margin = max(LATENCY_HYSTERESIS_MIN_MS, worst_score * LATENCY_HYSTERESIS_RATIO)
                if (worst_score - cand_score) < margin:
                    return {
                        "accepted": False,
                        "reason": "rejected_latency_hysteresis",
                        "compute_class": cclass,
                        "candidate_rtt_ms": cand_score,
                        "worst_peer": worst["node_id"],
                        "worst_score_ms": round(worst_score, 2),
                    }
                evicted_node = worst["node_id"]
                peers.pop(evicted_node, None)
                _sync_peer_endpoints(evicted_node, "evict")

        state = str(peer_data.get("state") or prev.get("state") or "online")
        endpoints = peer_data.get("endpoints")
        if endpoints is None:
            endpoints = prev.get("endpoints", [])
        active_tasks = peer_data.get("active_tasks")
        if active_tasks is None:
            active_tasks = prev.get("active_tasks", [])
        if not isinstance(active_tasks, list):
            active_tasks = []
        raw_ct = peer_data.get("compute_telemetry")
        if isinstance(raw_ct, dict) and raw_ct:
            ct_clean: dict[str, Any] = {}
            for ck in (
                "compute_class", "platform", "cpu_cores", "ram_gb",
                "gpu_summary", "vram_gb", "gpus", "active_model",
                "context_window", "tok_per_sec", "estimated_tok_per_sec",
                "ttft_ms", "speed_tier", "speed_source", "web_search_ready",
                "git_sha", "gitea_online", "discord_owner", "agy_available",
                "capabilities", "structured_capabilities", "fifo_status", "helper_status",
                "updated_at",
            ):
                if ck in raw_ct:
                    ct_clean[ck] = raw_ct[ck]
            if isinstance(ct_clean.get("gpus"), list):
                ct_clean["gpus"] = ct_clean["gpus"][:8]
            if isinstance(ct_clean.get("capabilities"), list):
                ct_clean["capabilities"] = [str(x)[:48] for x in ct_clean["capabilities"][:32]]
            if isinstance(ct_clean.get("structured_capabilities"), dict):
                sc_in = ct_clean["structured_capabilities"]
                ct_clean["structured_capabilities"] = {
                    "tools": [str(x)[:48] for x in (sc_in.get("tools") or [])[:32]],
                    "modules": [str(x)[:48] for x in (sc_in.get("modules") or [])[:32]],
                    "capable_offload_classes": [str(x)[:48] for x in (sc_in.get("capable_offload_classes") or [])[:16]],
                    "node_bound": [str(x)[:48] for x in (sc_in.get("node_bound") or [])[:16]],
                }
            if isinstance(ct_clean.get("fifo_status"), dict):
                fs_in = ct_clean["fifo_status"]
                ct_clean["fifo_status"] = {
                    k: fs_in[k] for k in ("gpu_status", "active_leases_count", "waiters_count", "gpu_idle_sec", "endpoint_count")
                    if k in fs_in
                }
            if isinstance(ct_clean.get("helper_status"), dict):
                hs_in = ct_clean["helper_status"]
                ct_clean["helper_status"] = {
                    k: hs_in[k] for k in (
                        "idle_helper_enabled", "willing_to_help", "reason",
                        "offloadable_classes", "helper_tasks_24h",
                        "max_helper_tasks_per_day", "helper_quota_remaining",
                    )
                    if k in hs_in
                }
            compute_telemetry = ct_clean
        else:
            compute_telemetry = prev.get("compute_telemetry") if isinstance(prev.get("compute_telemetry"), dict) else {}
        rec = {
            "node_id": node_id,
            "node_addr_fp": str(peer_data.get("node_addr_fp") or prev.get("node_addr_fp") or derive_node_id_hex(node_id)).upper(),
            "compute_class": cclass,
            "compute_telemetry": compute_telemetry,
            "pinned": pinned,
            "state": state,
            "transport": str(peer_data.get("transport") or prev.get("transport") or "hybrid"),
            "tls_mode": str(peer_data.get("tls_mode") or prev.get("tls_mode") or "none"),
            "lodge_web_url": str(peer_data.get("lodge_web_url") or prev.get("lodge_web_url") or ""),
            "endpoints": endpoints,
            "active_tasks": active_tasks[:12],
            "ewma_rtt_ms": round(float(new_rtt), 2) if new_rtt is not None else None,
            "timeout_rate": float(peer_data.get("timeout_rate", prev.get("timeout_rate", 0.0))),
            "last_seen": now_ts,
            "joined_at": prev.get("joined_at") or now_ts,
            "rank": prev.get("rank"),
            "rank_assigned_at": prev.get("rank_assigned_at", 0),
            "standby_reason": str(peer_data.get("standby_reason") or ""),
            "accepted": True,
            "evicted_peer": evicted_node,
        }
        peers[node_id] = rec
        _atomic_write_json(_peers_path(), reg)
        if state == "standby":
            _sync_peer_endpoints(node_id, "standby")
        elif state in ("offline", "left"):
            _sync_peer_endpoints(node_id, "evict")
        else:
            _sync_peer_endpoints(node_id, "register", endpoints)
            _sync_peer_endpoints(node_id, "resume")
        return rec

    return _with_lock("peers", _op)


def remove_peer(node_id: str) -> bool:
    def _op() -> bool:
        reg = _read_json(_peers_path(), {"peers": {}})
        peers = reg.setdefault("peers", {})
        existed = node_id in peers
        peers.pop(node_id, None)
        _atomic_write_json(_peers_path(), reg)
        _sync_peer_endpoints(node_id, "evict")
        return existed

    return _with_lock("peers", _op)


def list_peers() -> list[dict[str, Any]]:
    reg = _read_json(_peers_path(), {"peers": {}})
    peers = reg.get("peers", {})
    return sorted(peers.values(), key=lambda x: x.get("node_id", ""))


def resolve_peer_canonical_id(name: str) -> str:
    """Resolve a peer node_id case-insensitively against peers.json and memberships."""
    raw = (name or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    reg = _read_json(_peers_path(), {"peers": {}})
    peers = reg.get("peers", {})
    if raw in peers:
        return raw
    for k in peers.keys():
        if str(k).lower() == low:
            return str(k)
    st = load_swarm_state()
    for m in st.get("memberships") or []:
        mn = str(m.get("master_node") or "").strip()
        if mn and mn.lower() == low:
            return mn
    return raw


# ── Deterministic Blended Tier + Latency Dense Ranking (2..N) ───────────────

def compute_peer_composite_score(peer: dict[str, Any]) -> tuple[float, float]:
    """Compute (composite_score, effective_rtt_ms) for a non-master peer.
    Formula:
      eff_rtt = ewma_rtt_ms * (1.0 + 2.0 * timeout_rate)
      score   = tier_base - min(30.0, eff_rtt / 10.0)
    """
    ewma = float(peer.get("ewma_rtt_ms") if peer.get("ewma_rtt_ms") is not None else 50.0)
    to_rate = max(0.0, min(1.0, float(peer.get("timeout_rate") or 0.0)))
    eff_rtt = round(max(0.0, ewma) * (1.0 + 2.0 * to_rate), 3)
    cclass = str(peer.get("compute_class") or "full_compute")
    tier_base = TIER_BASE_SCORE.get(cclass, 50.0)
    penalty = min(30.0, eff_rtt / 10.0)
    score = round(tier_base - penalty, 3)
    return score, eff_rtt


def compute_own_ring_ranks(*, now: float | None = None, persist: bool = True) -> list[dict[str, Any]]:
    """Assign dense ranks 1..N for this node's Own Master Ring with hysteresis & dwell.
    - Rank 1 is ALWAYS this node (Master).
    - Non-master peers pack contiguously 2..N in descending composite score order
      (tie-break: lower effective_rtt_ms, then lexical node_id).
    - Swapping two previously ranked peers requires:
      1) incumbent dwell >= MIN_PEER_DWELL_SEC (60s), AND
      2) challenger beats incumbent by >= 20% eff_rtt OR >= 1.5 score pts (15ms equiv)
         OR strictly higher compute_class tier.
    """
    now_ts = int(time.time()) if now is None else int(now)
    st = load_swarm_state()
    self_node = st["node_id"]
    nfp = str(st.get("node_addr_fp") or local_node_addr_fp(self_node))
    own = st.get("own_ring") or {}
    own_rid = str(own.get("ring_id") or "")

    def _op() -> list[dict[str, Any]]:
        reg = _read_json(_peers_path(), {"peers": {}})
        peers_map = reg.setdefault("peers", {})
        admitted: list[dict[str, Any]] = []
        for nid, p in peers_map.items():
            if nid == self_node or p.get("state") in ("offline", "left"):
                continue
            score, eff_rtt = compute_peer_composite_score(p)
            admitted.append({
                "node_id": nid,
                "peer_ref": p,
                "compute_class": str(p.get("compute_class") or "full_compute"),
                "score": score,
                "eff_rtt": eff_rtt,
                "prev_rank": int(p.get("rank") or 0),
                "rank_assigned_at": int(p.get("rank_assigned_at") or 0),
                "pinned": bool(p.get("pinned", False)),
                "node_addr_fp": str(p.get("node_addr_fp") or derive_node_id_hex(nid)),
            })

        # Split previously ranked vs newcomers; sort each deterministically
        ranked_prev = [x for x in admitted if x["prev_rank"] >= 2]
        ranked_prev.sort(key=lambda x: (x["prev_rank"], -x["score"], x["eff_rtt"], x["node_id"]))
        newcomers = [x for x in admitted if x["prev_rank"] < 2]
        newcomers.sort(key=lambda x: (-x["score"], x["eff_rtt"], x["node_id"]))

        ordered = ranked_prev + newcomers

        # Bubble-promote challengers that satisfy hysteresis + dwell against incumbent ahead of them
        changed = True
        while changed:
            changed = False
            for i in range(1, len(ordered)):
                inc = ordered[i - 1]
                ch = ordered[i]
                # Determine if challenger naturally outranks incumbent
                ch_better = (ch["score"], -ch["eff_rtt"], "" if ch["node_id"] < inc["node_id"] else "z") > (
                    inc["score"], -inc["eff_rtt"], "" if inc["node_id"] < ch["node_id"] else "z"
                )
                if not ch_better:
                    continue
                # If incumbent had no prior rank, swap freely
                if inc["prev_rank"] < 2:
                    ordered[i - 1], ordered[i] = ch, inc
                    changed = True
                    continue
                # Higher compute_class tier always beats lower tier immediately;
                # within the same tier, enforce 60s dwell + 20% / 1.5pt hysteresis so Wi-Fi jitter never flaps!
                tier_upgrade = TIER_BASE_SCORE.get(ch["compute_class"], 0.0) > TIER_BASE_SCORE.get(inc["compute_class"], 0.0)
                if tier_upgrade:
                    ordered[i - 1], ordered[i] = ch, inc
                    changed = True
                    continue
                dwelled = (now_ts - inc["rank_assigned_at"]) >= MIN_PEER_DWELL_SEC
                if not dwelled:
                    continue
                score_gain = ch["score"] - inc["score"]
                rtt_ratio_gain = (
                    (inc["eff_rtt"] - ch["eff_rtt"]) / inc["eff_rtt"]
                    if inc["eff_rtt"] > 0 else 0.0
                )
                if score_gain >= RANK_SWAP_SCORE_HYSTERESIS or rtt_ratio_gain >= LATENCY_HYSTERESIS_RATIO:
                    ordered[i - 1], ordered[i] = ch, inc
                    changed = True

        master_addr = format_addr(own_rid, nfp) if RING_ID_RE.match(own_rid) else ""
        master_qos = encode_qos_tag("master", 1, REL_FLAG_OWN_LODGE | REL_FLAG_PINNED, DEFAULT_HOP_TTL)
        result: list[dict[str, Any]] = [{
            "rank": 1,
            "node_id": self_node,
            "role": "master",
            "compute_class": os.environ.get("LODGE_COMPUTE_CLASS", "full_compute"),
            "composite_score": None,
            "effective_rtt_ms": 0.0,
            "addr": master_addr,
            "qos_tag": master_qos,
            "pinned": True,
        }]

        dirty = False
        for idx, item in enumerate(ordered, start=2):
            p = item["peer_ref"]
            prev_r = int(p.get("rank") or 0)
            p["rank"] = idx
            p["composite_score"] = item["score"]
            p["effective_rtt_ms"] = item["eff_rtt"]
            if prev_r != idx or not p.get("rank_assigned_at"):
                p["rank_assigned_at"] = now_ts
                dirty = True
            p_addr = format_addr(own_rid, item["node_addr_fp"]) if RING_ID_RE.match(own_rid) else ""
            flags = REL_FLAG_SUBORDINATE | (REL_FLAG_PINNED if item["pinned"] else REL_FLAG_PREEMPTIBLE)
            p_qos = encode_qos_tag(item["compute_class"], idx, flags, DEFAULT_HOP_TTL)
            p["addr"] = p_addr
            p["qos_tag"] = p_qos
            result.append({
                "rank": idx,
                "node_id": item["node_id"],
                "role": "subordinate",
                "compute_class": item["compute_class"],
                "compute_telemetry": p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {},
                "composite_score": item["score"],
                "effective_rtt_ms": item["eff_rtt"],
                "addr": p_addr,
                "qos_tag": p_qos,
                "pinned": item["pinned"],
                "rank_assigned_at": p["rank_assigned_at"],
            })

        if persist and (dirty or ordered):
            _atomic_write_json(_peers_path(), reg)
        return result

    return _with_lock("peers", _op)


# ── Recruit Handshake State Machine (Timeout + Fibonacci + Anti-Sybil Cap) ──

def _cooldown_base_sec() -> int:
    try:
        return max(1, int(os.environ.get("SWARM_RECRUIT_COOLDOWN_BASE_SEC", DEFAULT_COOLDOWN_BASE_SEC)))
    except ValueError:
        return DEFAULT_COOLDOWN_BASE_SEC


def _fibonacci_cooldown_sec(miss_count: int) -> int:
    idx = max(0, min(miss_count - 1, len(FIBONACCI_STEPS) - 1))
    return FIBONACCI_STEPS[idx] * _cooldown_base_sec()


def _prune_and_expire_recruits(doc: dict[str, Any], now_ts: int) -> bool:
    changed = False
    pending = doc.setdefault("pending", {})
    cooldowns = doc.setdefault("cooldowns", {})
    history = doc.setdefault("history", [])

    expired_ids = [rid for rid, req in pending.items() if int(req.get("expires_at") or 0) <= now_ts]
    for rid in expired_ids:
        req = pending.pop(rid)
        from_node = req["from_node"]
        cd = cooldowns.get(from_node, {"miss_count": 0})
        miss_count = int(cd.get("miss_count", 0)) + 1
        cd_sec = _fibonacci_cooldown_sec(miss_count)
        cooldowns[from_node] = {
            "from_node": from_node,
            "miss_count": miss_count,
            "fib_step": FIBONACCI_STEPS[min(miss_count - 1, len(FIBONACCI_STEPS) - 1)],
            "cooldown_sec": cd_sec,
            "blocked_until": now_ts + cd_sec,
            "last_reason": "timeout",
            "updated_at": now_ts,
        }
        req["status"] = "expired"
        req["resolved_at"] = now_ts
        history.append(req)
        changed = True

    # Bound cooldown table size to defeat Sybil disk-bloat floods
    if len(cooldowns) > MAX_COOLDOWN_ENTRIES:
        ordered = sorted(cooldowns.items(), key=lambda kv: int(kv[1].get("blocked_until", 0)))
        for k, _ in ordered[: len(cooldowns) - MAX_COOLDOWN_ENTRIES]:
            cooldowns.pop(k, None)
        changed = True

    if len(history) > 50:
        doc["history"] = history[-50:]
        changed = True
    return changed


def receive_recruit(
    *,
    from_node: str,
    cluster_id: str,
    broker: str,
    reason: str = "",
    timeout_sec: int = DEFAULT_RECRUIT_TIMEOUT_SEC,
    transport: str = "hybrid",
    tls_mode: str = "none",
    request_id: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    if not NODE_ID_RE.match(from_node):
        raise ValueError("Invalid from_node")
    if not CLUSTER_ID_RE.match(cluster_id):
        raise ValueError("Invalid cluster_id")
    now_ts = int(time.time()) if now is None else int(now)
    timeout_sec = max(5, min(int(timeout_sec), 3600))

    def _op() -> dict[str, Any]:
        st = load_swarm_state()
        policy = st.get("recruit_policy", "ask_operator")
        doc = _read_json(_recruit_path(), {"pending": {}, "cooldowns": {}, "history": [], "global_hits": []})
        _prune_and_expire_recruits(doc, now_ts)

        if policy == "deny_all":
            _atomic_write_json(_recruit_path(), doc)
            return {"status": "rejected", "reason": "policy_deny_all"}

        cd = doc["cooldowns"].get(from_node)
        if cd and int(cd.get("blocked_until", 0)) > now_ts:
            rem = int(cd["blocked_until"]) - now_ts
            _atomic_write_json(_recruit_path(), doc)
            return {
                "status": "cooldown_blocked",
                "from_node": from_node,
                "remaining_sec": rem,
                "blocked_until": cd["blocked_until"],
                "miss_count": cd["miss_count"],
                "fib_step": cd["fib_step"],
            }

        # Deduplicate active pending request from same node
        for existing in doc["pending"].values():
            if existing.get("from_node") == from_node and existing.get("cluster_id") == cluster_id:
                _atomic_write_json(_recruit_path(), doc)
                return {"status": "already_pending", "request": existing}

        # Global anti-Sybil rate limit + pending queue cap
        hits = [int(t) for t in doc.get("global_hits", []) if (now_ts - int(t)) < GLOBAL_RECRUIT_BUCKET_WINDOW_SEC]
        if len(hits) >= GLOBAL_RECRUIT_BUCKET_MAX:
            doc["global_hits"] = hits
            _atomic_write_json(_recruit_path(), doc)
            return {"status": "rate_limited", "reason": "global_recruit_bucket_exhausted"}
        if len(doc["pending"]) >= MAX_PENDING_RECRUITS:
            _atomic_write_json(_recruit_path(), doc)
            return {"status": "queue_full", "reason": f"max_pending_recruits_{MAX_PENDING_RECRUITS}"}
        hits.append(now_ts)
        doc["global_hits"] = hits

        rid = request_id if (request_id and REQUEST_ID_RE.match(request_id)) else f"rec-{now_ts}-{secrets.token_hex(4)}"
        req = {
            "request_id": rid,
            "from_node": from_node,
            "cluster_id": cluster_id,
            "broker": broker.strip(),
            "reason": reason[:200],
            "transport": transport if transport in VALID_TRANSPORTS else "hybrid",
            "tls_mode": tls_mode if tls_mode in VALID_TLS_MODES else "none",
            "received_at": now_ts,
            "timeout_sec": timeout_sec,
            "expires_at": now_ts + timeout_sec,
            "status": "pending",
        }

        if policy == "auto_accept_psk" and read_secret("SWARM_CLUSTER_PSK"):
            req["status"] = "accepted"
            req["resolved_at"] = now_ts
            doc["cooldowns"].pop(from_node, None)
            doc["history"].append(req)
            _atomic_write_json(_recruit_path(), doc)
            join_swarm(cluster_id=cluster_id, broker=broker, transport=req["transport"], tls_mode=req["tls_mode"])
            return {"status": "auto_accepted", "request": req}

        doc["pending"][rid] = req
        _atomic_write_json(_recruit_path(), doc)
        return {"status": "pending", "request": req}

    return _with_lock("recruit", _op)


def accept_recruit(request_id: str, now: float | None = None) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op() -> dict[str, Any]:
        doc = _read_json(_recruit_path(), {"pending": {}, "cooldowns": {}, "history": []})
        _prune_and_expire_recruits(doc, now_ts)
        req = doc["pending"].pop(request_id, None)
        if not req:
            _atomic_write_json(_recruit_path(), doc)
            return {"status": "not_found_or_expired", "request_id": request_id}
        req["status"] = "accepted"
        req["resolved_at"] = now_ts
        doc["cooldowns"].pop(req["from_node"], None)
        doc["history"].append(req)
        _atomic_write_json(_recruit_path(), doc)
        st = None
        if read_secret("SWARM_CLUSTER_PSK") and req.get("broker"):
            st = join_swarm(
                cluster_id=req["cluster_id"],
                broker=req["broker"],
                transport=req.get("transport", "hybrid"),
                tls_mode=req.get("tls_mode", "none"),
            )
        return {"status": "accepted", "request": req, "swarm_state": st}

    return _with_lock("recruit", _op)


def deny_recruit(request_id: str, reason: str = "operator_denied", now: float | None = None) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op() -> dict[str, Any]:
        doc = _read_json(_recruit_path(), {"pending": {}, "cooldowns": {}, "history": []})
        _prune_and_expire_recruits(doc, now_ts)
        req = doc["pending"].pop(request_id, None)
        if not req:
            _atomic_write_json(_recruit_path(), doc)
            return {"status": "not_found_or_expired", "request_id": request_id}
        from_node = req["from_node"]
        cd = doc["cooldowns"].get(from_node, {"miss_count": 0})
        miss_count = int(cd.get("miss_count", 0)) + 1
        cd_sec = _fibonacci_cooldown_sec(miss_count)
        doc["cooldowns"][from_node] = {
            "from_node": from_node,
            "miss_count": miss_count,
            "fib_step": FIBONACCI_STEPS[min(miss_count - 1, len(FIBONACCI_STEPS) - 1)],
            "cooldown_sec": cd_sec,
            "blocked_until": now_ts + cd_sec,
            "last_reason": reason[:120],
            "updated_at": now_ts,
        }
        req["status"] = "denied"
        req["deny_reason"] = reason[:120]
        req["resolved_at"] = now_ts
        doc["history"].append(req)
        _atomic_write_json(_recruit_path(), doc)
        return {"status": "denied", "request": req, "cooldown": doc["cooldowns"][from_node]}

    return _with_lock("recruit", _op)


def clear_recruit_cooldown(from_node: str) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        doc = _read_json(_recruit_path(), {"pending": {}, "cooldowns": {}, "history": []})
        existed = from_node in doc.get("cooldowns", {})
        doc.setdefault("cooldowns", {}).pop(from_node, None)
        _atomic_write_json(_recruit_path(), doc)
        return {"status": "cleared" if existed else "not_found", "from_node": from_node}

    return _with_lock("recruit", _op)


def get_recruit_queue(now: float | None = None) -> dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)

    def _op() -> dict[str, Any]:
        doc = _read_json(_recruit_path(), {"pending": {}, "cooldowns": {}, "history": []})
        if _prune_and_expire_recruits(doc, now_ts):
            _atomic_write_json(_recruit_path(), doc)
        pending_list = []
        for req in sorted(doc["pending"].values(), key=lambda r: r.get("received_at", 0)):
            item = dict(req)
            item["remaining_sec"] = max(0, int(item.get("expires_at", 0)) - now_ts)
            pending_list.append(item)
        cooldown_list = []
        for cd in sorted(doc["cooldowns"].values(), key=lambda c: c.get("from_node", "")):
            item = dict(cd)
            rem = max(0, int(item.get("blocked_until", 0)) - now_ts)
            item["remaining_sec"] = rem
            item["active"] = rem > 0
            cooldown_list.append(item)
        return {
            "policy": load_swarm_state().get("recruit_policy", "ask_operator"),
            "now": now_ts,
            "pending": pending_list,
            "cooldowns": cooldown_list,
            "history": doc.get("history", [])[-20:],
        }

    return _with_lock("recruit", _op)


def full_status(now: float | None = None) -> dict[str, Any]:
    st = load_swarm_state()
    recruits = get_recruit_queue(now=now)
    ranks = compute_own_ring_ranks(now=now, persist=False)
    peers = list_peers()
    clk = get_clock_state()
    rings = list_rings()
    return {
        "state": st,
        "rings": rings,
        "ranks": ranks,
        "clock": {
            "hlc_ms": clk.get("hlc_ms"),
            "hlc_cnt": clk.get("hlc_cnt"),
            "coord_offset_ms": clk.get("coord_offset_ms", 0.0),
            "tx_seq": clk.get("tx_seq", 0),
        },
        "tier_quotas": _tier_quotas(),
        "peers": peers,
        "peer_count": len(peers),
        "recruits": recruits,
    }


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Blue Lodge Sovereign Swarm Protocol Engine (v2.3 Dual-Ring mTLS)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("rings")

    p_ranks = sub.add_parser("ranks")
    p_ranks.add_argument("--now", type=float, default=None)
    p_ranks.add_argument("--no-persist", action="store_true")

    p_host = sub.add_parser("host")
    p_host.add_argument("--cluster-id", required=True)
    p_host.add_argument("--broker", required=True)
    p_host.add_argument("--transport", default="hybrid")
    p_host.add_argument("--tls-mode", default="none")
    p_host.add_argument("--recruit-policy", default="ask_operator")
    p_host.add_argument("--ca-file", default="")
    p_host.add_argument("--cert-file", default="")
    p_host.add_argument("--key-file", default="")
    p_host.add_argument("--ring-id", default="")

    p_ior = sub.add_parser("init-own-ring")
    p_ior.add_argument("--slug", required=True)
    p_ior.add_argument("--broker", required=True)
    p_ior.add_argument("--tls-mode", default="mtls")
    p_ior.add_argument("--ca-file", default="")
    p_ior.add_argument("--cert-file", default="")
    p_ior.add_argument("--key-file", default="")
    p_ior.add_argument("--ring-id", default="")

    p_madd = sub.add_parser("membership-add")
    p_madd.add_argument("--stdin", action="store_true")
    p_madd.add_argument("--ring-id", default="")
    p_madd.add_argument("--slug", default="")
    p_madd.add_argument("--broker", default="")
    p_madd.add_argument("--master-node", default="")
    p_madd.add_argument("--tls-mode", default="mtls")
    p_madd.add_argument("--ca-file", default="")
    p_madd.add_argument("--cert-file", default="")
    p_madd.add_argument("--key-file", default="")
    p_madd.add_argument("--psk", default="")
    p_madd.add_argument("--assigned-rank", type=int, default=2)
    p_madd.add_argument("--pinned", action="store_true")
    p_madd.add_argument("--now", type=float, default=None)

    p_mrem = sub.add_parser("membership-remove")
    p_mrem.add_argument("--ring-id", required=True)

    p_inv = sub.add_parser("invite")
    p_inv.add_argument("--ttl", type=int, default=900)
    p_inv.add_argument("--broker", default="")
    p_inv.add_argument("--for-node", default="")
    p_inv.add_argument("--enroll-url", default="")
    p_inv.add_argument("--with-enroll", action="store_true")

    p_join = sub.add_parser("join")
    p_join.add_argument("--stdin", action="store_true", help="Read JSON join params from stdin (keeps PSK/invite off argv)")
    p_join.add_argument("--invite", default="")
    p_join.add_argument("--cluster-id", default="")
    p_join.add_argument("--broker", default="")
    p_join.add_argument("--psk", default="")
    p_join.add_argument("--transport", default="hybrid")
    p_join.add_argument("--tls-mode", default="none")
    p_join.add_argument("--ca-file", default="")
    p_join.add_argument("--cert-file", default="")
    p_join.add_argument("--key-file", default="")
    p_join.add_argument("--ring-id", default="")
    p_join.add_argument("--foreign", action="store_true")

    p_sb = sub.add_parser("standby")
    p_sb.add_argument("--reason", default="operator")
    sub.add_parser("resume")
    sub.add_parser("leave")

    p_pol = sub.add_parser("set-policy")
    p_pol.add_argument("--policy", required=True)

    p_pt = sub.add_parser("set-peer-trust")
    p_pt.add_argument("--policy", required=True)

    p_sign = sub.add_parser("sign")
    p_sign.add_argument("--json", required=True)
    p_sign.add_argument("--topic", default="")
    p_sign.add_argument("--cluster-id", default="")
    p_sign.add_argument("--ring-id", default="")
    p_sign.add_argument("--addr", default="")
    p_sign.add_argument("--qos-tag", default="")

    p_ver = sub.add_parser("verify")
    p_ver.add_argument("--json", required=True)
    p_ver.add_argument("--no-replay", action="store_true")
    p_ver.add_argument("--now", type=float, default=None)
    p_ver.add_argument("--expected-topic", default="")
    p_ver.add_argument("--expected-cluster-id", default="")
    p_ver.add_argument("--expected-ring-id", default="")

    p_ae = sub.add_parser("addr-encode")
    p_ae.add_argument("--ring-id", required=True)
    p_ae.add_argument("--node-fp", required=True)

    p_qe = sub.add_parser("qos-encode")
    p_qe.add_argument("--tier", default="full_compute")
    p_qe.add_argument("--rank", type=int, default=2)
    p_qe.add_argument("--rel-flags", type=int, default=0)
    p_qe.add_argument("--hop-ttl", type=int, default=DEFAULT_HOP_TTL)

    p_rec = sub.add_parser("recruit-receive")
    p_rec.add_argument("--from-node", required=True)
    p_rec.add_argument("--cluster-id", required=True)
    p_rec.add_argument("--broker", required=True)
    p_rec.add_argument("--reason", default="")
    p_rec.add_argument("--timeout", type=int, default=DEFAULT_RECRUIT_TIMEOUT_SEC)
    p_rec.add_argument("--transport", default="hybrid")
    p_rec.add_argument("--tls-mode", default="none")
    p_rec.add_argument("--request-id", default="")
    p_rec.add_argument("--now", type=float, default=None)

    p_rq = sub.add_parser("recruits")
    p_rq.add_argument("--now", type=float, default=None)

    p_acc = sub.add_parser("recruit-accept")
    p_acc.add_argument("--request-id", required=True)
    p_acc.add_argument("--now", type=float, default=None)

    p_den = sub.add_parser("recruit-deny")
    p_den.add_argument("--request-id", required=True)
    p_den.add_argument("--reason", default="operator_denied")
    p_den.add_argument("--now", type=float, default=None)

    p_clr = sub.add_parser("recruit-clear-cooldown")
    p_clr.add_argument("--from-node", required=True)

    p_pu = sub.add_parser("peer-upsert")
    p_pu.add_argument("--json", required=True)
    p_pu.add_argument("--now", type=float, default=None)

    p_pr = sub.add_parser("peer-remove")
    p_pr.add_argument("--node-id", required=True)

    args = p.parse_args(argv)
    try:
        if args.cmd == "status":
            out = full_status()
        elif args.cmd == "rings":
            out = list_rings()
        elif args.cmd == "ranks":
            out = {"ranks": compute_own_ring_ranks(now=args.now, persist=not args.no_persist)}
        elif args.cmd == "host":
            out = host_swarm(
                args.cluster_id, args.broker, args.transport, args.tls_mode,
                args.recruit_policy, args.ca_file, args.cert_file, args.key_file,
                ring_id=args.ring_id,
            )
        elif args.cmd == "init-own-ring":
            out = init_own_ring(
                args.slug, args.broker, tls_mode=args.tls_mode,
                ca_file=args.ca_file, cert_file=args.cert_file, key_file=args.key_file,
                ring_id=args.ring_id,
            )
        elif args.cmd == "membership-add":
            if args.stdin:
                mp = json.loads(sys.stdin.read(1 << 16) or "{}")
                out = add_membership(
                    ring_id=str(mp.get("ring_id") or ""),
                    slug=str(mp.get("slug") or ""),
                    broker_url=str(mp.get("broker_url") or mp.get("broker") or ""),
                    master_node=str(mp.get("master_node") or ""),
                    tls_mode=str(mp.get("tls_mode") or "mtls"),
                    ca_file=str(mp.get("ca_file") or ""),
                    cert_file=str(mp.get("cert_file") or ""),
                    key_file=str(mp.get("key_file") or ""),
                    psk=str(mp.get("psk") or ""),
                    assigned_rank=int(mp.get("assigned_rank") or 2),
                    pinned=bool(mp.get("pinned", False)),
                    now=args.now,
                )
            else:
                out = add_membership(
                    ring_id=args.ring_id, slug=args.slug, broker_url=args.broker,
                    master_node=args.master_node, tls_mode=args.tls_mode,
                    ca_file=args.ca_file, cert_file=args.cert_file, key_file=args.key_file,
                    psk=args.psk, assigned_rank=args.assigned_rank, pinned=args.pinned, now=args.now,
                )
        elif args.cmd == "membership-remove":
            out = remove_membership(args.ring_id)
        elif args.cmd == "invite":
            out = create_invite_bundle(
                args.ttl, args.broker,
                for_node=args.for_node, enroll_url=args.enroll_url,
                include_enroll_token=args.with_enroll,
            )
        elif args.cmd == "join":
            if args.stdin:
                jp = json.loads(sys.stdin.read(1 << 16) or "{}")
                out = join_swarm(
                    invite_token=str(jp.get("invite") or ""),
                    cluster_id=str(jp.get("cluster_id") or ""),
                    broker=str(jp.get("broker") or ""),
                    psk=str(jp.get("psk") or ""),
                    transport=str(jp.get("transport") or "hybrid"),
                    tls_mode=str(jp.get("tls_mode") or "none"),
                    ca_file=str(jp.get("ca_file") or ""),
                    cert_file=str(jp.get("cert_file") or ""),
                    key_file=str(jp.get("key_file") or ""),
                    ring_id=str(jp.get("ring_id") or ""),
                    as_foreign_membership=bool(jp.get("foreign", False)),
                )
            else:
                out = join_swarm(
                    invite_token=args.invite, cluster_id=args.cluster_id,
                    broker=args.broker, psk=args.psk, transport=args.transport,
                    tls_mode=args.tls_mode, ca_file=args.ca_file,
                    cert_file=args.cert_file, key_file=args.key_file,
                    ring_id=args.ring_id, as_foreign_membership=args.foreign,
                )
        elif args.cmd == "standby":
            out = set_standby(args.reason)
        elif args.cmd == "resume":
            out = clear_standby()
        elif args.cmd == "leave":
            out = leave_swarm()
        elif args.cmd == "set-policy":
            if args.policy not in VALID_RECRUIT_POLICIES:
                raise ValueError(f"Invalid policy: {args.policy}")
            st = load_swarm_state()
            st["recruit_policy"] = args.policy
            out = save_swarm_state(st)
        elif args.cmd == "set-peer-trust":
            out = set_peer_tool_trust(args.policy)
        elif args.cmd == "sign":
            out = sign_frame(
                json.loads(args.json), topic=args.topic, cluster_id=args.cluster_id,
                ring_id=args.ring_id, addr=args.addr, qos_tag=args.qos_tag,
            )
        elif args.cmd == "verify":
            ok, reason = verify_frame(
                json.loads(args.json),
                now=args.now,
                check_replay=not args.no_replay,
                expected_topic=args.expected_topic,
                expected_cluster_id=args.expected_cluster_id,
                expected_ring_id=args.expected_ring_id,
            )
            out = {"valid": ok, "reason": reason}
            print(json.dumps(out))
            return 0 if ok else 2
        elif args.cmd == "addr-encode":
            a = format_addr(args.ring_id, args.node_fp)
            out = {"addr": a, "bytes_hex": pack_addr_bytes(args.ring_id, args.node_fp).hex().upper()}
        elif args.cmd == "qos-encode":
            t = encode_qos_tag(args.tier, args.rank, args.rel_flags, args.hop_ttl)
            out = decode_qos_tag(t)
        elif args.cmd == "recruit-receive":
            out = receive_recruit(
                from_node=args.from_node, cluster_id=args.cluster_id,
                broker=args.broker, reason=args.reason, timeout_sec=args.timeout,
                transport=args.transport, tls_mode=args.tls_mode,
                request_id=args.request_id, now=args.now,
            )
        elif args.cmd == "recruits":
            out = get_recruit_queue(now=args.now)
        elif args.cmd == "recruit-accept":
            out = accept_recruit(args.request_id, now=args.now)
        elif args.cmd == "recruit-deny":
            out = deny_recruit(args.request_id, reason=args.reason, now=args.now)
        elif args.cmd == "recruit-clear-cooldown":
            out = clear_recruit_cooldown(args.from_node)
        elif args.cmd == "peer-upsert":
            out = upsert_peer(json.loads(args.json), now=args.now)
        elif args.cmd == "peer-remove":
            out = {"removed": remove_peer(args.node_id), "node_id": args.node_id}
        else:
            return 1
        print(json.dumps(out))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
