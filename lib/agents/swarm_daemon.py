#!/usr/bin/env python3
"""Blue Lodge Sovereign Swarm Control-Plane & Agent-Mesh Daemon (v2.3 Dual-Ring mTLS).

Bridges live MQTT (LAN / Wi-Fi / Tailscale / WAN / TLS 1.3 mTLS) to swarm_protocol.py:
- Uses 0600 XDG_CONFIG_HOME mosquitto option files so MQTT passwords & TLS paths NEVER
  appear in process argv (/proc/<pid>/cmdline or ps aux).
- Multiplexes multiple logical rings (`own_ring` + `memberships[K=8]`) that share the
  same `(broker_url, tls_mode, ca_file, cert_file, key_file)` onto a single mTLS
  `mosquitto_sub` connection, spawning parallel threads only for distinct brokers/certs.
- Supports both v2.3 `bl/<ring_id>/...` and legacy `lodge/swarm/<slug>/...` topics.
- Stamps & verifies 8-byte immutable address (`addr`), 2-byte QoS tag (`qos_tag`),
  per-ring HMAC-SHA256, 64-bit sliding replay window, and `hop_ttl > 0` cycle guard.
- Automatic monotonic RTT Ping/Pong + Cristian's Algorithm soft clock offset.
- Outbound/inbound Tier B Recruit requests with Fibonacci cooldown replies.
- Signed Agent-to-Agent (Antigravity <-> Antigravity) MQTT message bus.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import gzip
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(LODGE_DIR / "lib" / "agents"))

import swarm_protocol  # noqa: E402
import swarm_dialogue  # noqa: E402

TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
DISCORD_CHANNEL_ID_RE = re.compile(r"^[0-9]{15,22}$")
VALID_EXECUTION_CLASSES = ("serial_wait", "failback")
DEFAULT_STALL_TIMEOUT_SEC = 900
DEFAULT_SERIAL_MAX_WALL_SEC = 7200
DEFAULT_FAILBACK_GRACE_SEC = 30
DEFAULT_SWARM_MAX_TURNS = 200


def _resolve_swarm_max_turns(requested: Any = None) -> int:
    """Every MQTT-delegated ReAct task receives the full 200-turn budget like local tasks."""
    ceiling = max(DEFAULT_SWARM_MAX_TURNS, int(os.environ.get("SWARM_MAX_TURNS_CEILING", "200") or 200))
    try:
        req = int(requested or DEFAULT_SWARM_MAX_TURNS)
    except (TypeError, ValueError):
        req = DEFAULT_SWARM_MAX_TURNS
    return max(DEFAULT_SWARM_MAX_TURNS, min(req, ceiling))
_TELEMETRY_LOCK = threading.Lock()
_TELEMETRY_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_RUNNING_TASKS_LOCK = threading.Lock()
_RUNNING_SWARM_TASKS: dict[str, dict[str, Any]] = {}
_DIALOGUE_MANAGER: swarm_dialogue.DialogueWakeManager | None = None


def _detect_platform() -> str:
    if os.environ.get("TERMUX_VERSION") or shutil.which("termux-info"):
        return "android_termux"
    try:
        ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
        if "microsoft" in ver or "wsl" in ver:
            return "wsl2"
    except OSError:
        pass
    if os.path.exists("/var/run/secrets/kubernetes.io"):
        return "k3s"
    return sys.platform


def _read_ram_gb() -> float | None:
    try:
        for ln in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("MemTotal:"):
                kb = int(ln.split()[1])
                return round(kb / (1024.0 * 1024.0), 1)
    except Exception:
        pass
    return None


def _probe_gpus() -> tuple[list[dict[str, Any]], str, float]:
    """Cross-platform GPU probe (safe no-op on mobile/Termux/CPU-only nodes)."""
    if not shutil.which("nvidia-smi"):
        return [], "CPU-only", 0.0
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, check=False, timeout=2.5,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return [], "CPU-only", 0.0
        gpus: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        total_vram = 0.0
        for ln in res.stdout.strip().splitlines():
            parts = [x.strip() for x in ln.split(",", 1)]
            if len(parts) != 2:
                continue
            name = re.sub(r"^NVIDIA\s+GeForce\s+", "", parts[0]).strip()
            try:
                vram_gb = round(float(parts[1]) / 1024.0, 1)
            except ValueError:
                vram_gb = 0.0
            gpus.append({"name": name, "vram_gb": vram_gb})
            counts[name] = counts.get(name, 0) + 1
            total_vram += vram_gb
        if not gpus:
            return [], "CPU-only", 0.0
        summary_parts = [f"{cnt}x {nm}" if cnt > 1 else nm for nm, cnt in counts.items()]
        summary = f"{' + '.join(summary_parts)} ({int(round(total_vram))}GB)"
        return gpus[:8], summary, round(total_vram, 1)
    except Exception:
        return [], "CPU-only", 0.0


def _infer_model_params_b(model_name: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB]\b", model_name or "")
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    m2 = re.search(r"[eE](\d+(?:\.\d+)?)[bB]\b", model_name or "")
    if m2:
        try:
            return float(m2.group(1))
        except ValueError:
            return None
    return None


def _estimate_tok_per_sec(vram_gb: float, model_name: str, compute_class: str, gpu_summary: str) -> float:
    """Transparent fallback speed estimate (tok/s) when an endpoint has not been benchmarked yet."""
    params_b = _infer_model_params_b(model_name)
    low_gpu = (gpu_summary or "").lower()
    if vram_gb <= 0.0:
        if compute_class == "thin_client":
            return 0.0
        if params_b and params_b <= 4.0:
            return 14.0
        if params_b and params_b <= 10.0:
            return 7.0
        return 4.0
    # Rough memory-bandwidth tiering for consumer GPUs
    bw_factor = 1.0
    if any(k in low_gpu for k in ("4090", "5090", "a100", "h100")):
        bw_factor = 2.6
    elif any(k in low_gpu for k in ("4080", "3090", "3080", "5080", "a6000")):
        bw_factor = 2.0
    elif any(k in low_gpu for k in ("4070", "4060", "3070", "5070", "7900")):
        bw_factor = 1.35
    if params_b is None:
        base = 24.0
    elif params_b <= 4.0:
        base = 75.0
    elif params_b <= 9.0:
        base = 48.0
    elif params_b <= 16.0:
        base = 30.0
    elif params_b <= 32.0:
        base = 18.0
    else:
        base = 10.0
    return round(base * bw_factor, 1)


def _speed_tier(tok_s: float) -> str:
    if tok_s >= 60.0:
        return "ultra"
    if tok_s >= 25.0:
        return "fast"
    if tok_s >= 12.0:
        return "medium"
    if tok_s > 0.0:
        return "slow"
    return "relay_only"


def _read_primary_local_endpoint() -> dict[str, Any]:
    """Read primary enabled local/standalone endpoint metadata from .george/endpoints.json."""
    ep_file = swarm_protocol._george_dir() / "endpoints.json"
    if not ep_file.is_file():
        return {}
    try:
        doc = json.loads(ep_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}
    eps = doc.get("endpoints") or {}
    if not isinstance(eps, dict):
        return {}
    # Prefer the first interactive objective endpoint if enabled & local
    preferred_ids: list[str] = []
    obj_inter = ((doc.get("objectives") or {}).get("interactive")) or []
    if isinstance(obj_inter, list):
        for item in obj_inter:
            eid = str(item).split("@", 1)[0].strip()
            if eid:
                preferred_ids.append(eid)
    candidates: list[dict[str, Any]] = []
    for eid in preferred_ids:
        ep = eps.get(eid)
        if isinstance(ep, dict) and ep.get("enabled") and not ep.get("standby") and ep.get("kind") in ("local_managed", "standalone_shared"):
            candidates.append(ep)
    for ep in eps.values():
        if isinstance(ep, dict) and ep.get("enabled") and not ep.get("standby") and ep.get("kind") in ("local_managed", "standalone_shared"):
            if ep not in candidates:
                candidates.append(ep)
    if not candidates:
        # Fall back to any enabled endpoint (e.g. cloud API on a thin client)
        for ep in eps.values():
            if isinstance(ep, dict) and ep.get("enabled") and not ep.get("standby"):
                candidates.append(ep)
    if not candidates:
        return {}
    candidates.sort(key=lambda e: (0 if e.get("kind") == "local_managed" else 1, int(e.get("tier_hint") or 99)))
    return {
        "node_compute_class": str((doc.get("node_profile") or {}).get("compute_class") or ""),
        "endpoint": candidates[0],
    }


def _read_active_model_profile() -> tuple[str, int | None]:
    """Read active model profile name & context window from .george/models/active_profile.json."""
    gdir = swarm_protocol._george_dir()
    ap_file = gdir / "models" / "active_profile.json"
    if not ap_file.is_file():
        return "", None
    try:
        ap = json.loads(ap_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return "", None
    if not isinstance(ap, dict):
        return "", None
    name = str(ap.get("name") or "").strip()
    if not name:
        return "", None
    ctx_win: int | None = None
    prof_file = gdir / "models" / "profiles" / f"{name}.json"
    if prof_file.is_file():
        try:
            prof = json.loads(prof_file.read_text(encoding="utf-8", errors="replace"))
            srv = prof.get("server") if isinstance(prof, dict) else None
            if isinstance(srv, dict):
                ctx_val = int(srv.get("ctx") or 0)
                if ctx_val > 0:
                    ctx_win = ctx_val
        except Exception:
            pass
    return name, ctx_win


def collect_compute_telemetry(*, force: bool = False) -> dict[str, Any]:
    """Collect cross-platform compute power & estimated inference speed telemetry (60s cached)."""
    now = time.monotonic()
    with _TELEMETRY_LOCK:
        if not force and _TELEMETRY_CACHE["data"] is not None and (now - float(_TELEMETRY_CACHE["ts"])) < 60.0:
            return dict(_TELEMETRY_CACHE["data"])

    ep_info = _read_primary_local_endpoint()
    ep = ep_info.get("endpoint") or {}
    cclass = (
        os.environ.get("LODGE_COMPUTE_CLASS", "").strip()
        or ep_info.get("node_compute_class", "").strip()
        or "full_compute"
    )
    if cclass not in swarm_protocol.VALID_COMPUTE_CLASSES:
        cclass = "full_compute"

    gpus, gpu_summary, vram_gb = _probe_gpus()
    cpu_cores = os.cpu_count() or 1
    ram_gb = _read_ram_gb()
    prof_model, prof_ctx = _read_active_model_profile()
    ep_model = str(ep.get("model") or "").strip()
    active_model = prof_model or ep_model or str(os.environ.get("LLM_MODEL") or "")
    ctx_win = prof_ctx or (int(ep.get("context_window") or 0) or None)
    # Ignore stale endpoint benchmark figures if active_profile.json switched to a different model
    if prof_model and ep_model and prof_model != ep_model:
        bench = {}
    else:
        bench = ep.get("benchmark") if isinstance(ep.get("benchmark"), dict) else {}
    measured_tps = bench.get("tok_per_sec")
    try:
        measured_tps = round(float(measured_tps), 1) if measured_tps is not None else None
    except (TypeError, ValueError):
        measured_tps = None
    ttft_ms = bench.get("ttft_ms")
    try:
        ttft_ms = round(float(ttft_ms), 1) if ttft_ms is not None else None
    except (TypeError, ValueError):
        ttft_ms = None

    if measured_tps is not None and measured_tps > 0:
        est_tps = measured_tps
        speed_source = "benchmark"
    else:
        est_tps = _estimate_tok_per_sec(vram_gb, active_model, cclass, gpu_summary)
        speed_source = "estimated"

    web_ready = (
        (LODGE_DIR / "lib" / "tools" / "search_router.py").is_file()
        or (LODGE_DIR / "lib" / "tools" / "searxng_backend.py").is_file()
        or bool(shutil.which("curl"))
    )

    caps: list[str] = ["swarm", "dialogue"]
    if web_ready:
        caps.append("web_search")
    structured_caps: dict[str, Any] = {
        "tools": list(caps),
        "modules": [],
        "capable_offload_classes": ["web_research", "summarization"] if web_ready else ["summarization"],
        "node_bound": ["sdr", "lan_security", "capital_execution", "local_discord", "smart_home_cast"],
    }
    try:
        core_dir = str(LODGE_DIR / "lib" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import ecotype_probe  # noqa: E402
        caps = ecotype_probe.compute_swarm_capabilities()
        structured_caps = ecotype_probe.compute_structured_capabilities()
    except Exception:
        pass

    git_sha = ""
    try:
        r_sha = subprocess.run(
            ["git", "-c", f"safe.directory={LODGE_DIR}", "-C", str(LODGE_DIR), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=False, timeout=2.5,
        )
        if r_sha.returncode == 0:
            git_sha = (r_sha.stdout or "").strip()
    except Exception:
        pass

    gitea_online = False
    discord_owner = False
    agy_available = False
    try:
        import swarm_proposals  # noqa: E402
        gitea_online = swarm_proposals.is_local_gitea_online(timeout=1.5)
        discord_owner = swarm_proposals._has_discord_owner_configured()
        agy_available = bool(swarm_proposals.detect_agy_binary())
    except Exception:
        pass

    sc_tools = set(structured_caps.get("tools") or caps)
    if gitea_online:
        sc_tools.add("gitea_host")
    if discord_owner:
        sc_tools.add("discord_owner")
    if agy_available:
        sc_tools.add("agy_cli")
    structured_caps["tools"] = sorted(sc_tools)

    live_fifo: dict[str, Any] = {}
    live_helper: dict[str, Any] = {}
    try:
        import swarm_offload  # noqa: E402
        live_snap = swarm_offload.collect_live_fifo_and_helper_state(structured_caps=structured_caps)
        live_fifo = live_snap.get("fifo_status") or {}
        live_helper = live_snap.get("helper_status") or {}
    except Exception:
        pass

    data = {
        "compute_class": cclass,
        "platform": _detect_platform(),
        "cpu_cores": cpu_cores,
        "ram_gb": ram_gb,
        "gpu_summary": gpu_summary,
        "vram_gb": vram_gb,
        "gpus": gpus,
        "active_model": active_model,
        "context_window": ctx_win,
        "tok_per_sec": measured_tps,
        "estimated_tok_per_sec": est_tps,
        "ttft_ms": ttft_ms,
        "speed_tier": _speed_tier(est_tps),
        "speed_source": speed_source,
        "web_search_ready": web_ready,
        "git_sha": git_sha,
        "gitea_online": gitea_online,
        "discord_owner": discord_owner,
        "agy_available": agy_available,
        "capabilities": caps,
        "structured_capabilities": structured_caps,
        "fifo_status": live_fifo,
        "helper_status": live_helper,
        "updated_at": int(time.time()),
    }
    with _TELEMETRY_LOCK:
        _TELEMETRY_CACHE["ts"] = now
        _TELEMETRY_CACHE["data"] = data

    # Persist for zero-overhead Rust UI reads (tasks.rs -> SWARM_MESH Rank #1 card)
    try:
        swarm_protocol._atomic_write_json(swarm_protocol._swarm_dir() / "self_telemetry.json", data)
    except Exception:
        pass
    return dict(data)


def _mqtt_broker_parts(broker: str) -> tuple[str, int]:
    b = (broker or os.environ.get("MQTT_BROKER", "127.0.0.1")).strip()
    is_tls = b.startswith("tls://") or b.startswith("mqtts://")
    if "://" in b:
        b = b.split("://", 1)[1]
    if ":" in b:
        h, p = b.rsplit(":", 1)
        try:
            return h, int(p)
        except ValueError:
            return h, (8883 if is_tls else 1883)
    return b, (8883 if is_tls else int(os.environ.get("MQTT_PORT", "1883")))


def collect_active_rings(
    st: dict[str, Any] | None = None,
    *,
    cluster_id: str = "",
    broker: str = "",
) -> list[dict[str, Any]]:
    """Collect all active logical rings (own_ring + memberships[K=8]) for multiplexing."""
    st = st or swarm_protocol.load_swarm_state()
    rings: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    own = st.get("own_ring") or {}
    own_rid = str(own.get("ring_id") or "").upper()
    own_brk = broker or str(own.get("broker_url") or st.get("broker") or "")
    if own_rid and own_brk:
        rings.append({
            "kind": "own_ring",
            "ring_id": own_rid,
            "slug": cluster_id or str(own.get("slug") or st.get("cluster_id") or ""),
            "broker_url": own_brk,
            "tls_mode": str(own.get("tls_mode") or st.get("tls_mode") or "none"),
            "ca_file": str(own.get("ca_file") or (st.get("tls") or {}).get("ca_file") or ""),
            "cert_file": str(own.get("cert_file") or (st.get("tls") or {}).get("cert_file") or ""),
            "key_file": str(own.get("key_file") or (st.get("tls") or {}).get("key_file") or ""),
            "assigned_rank": 1,
            "master_node": st.get("node_id") or swarm_protocol._local_node_id(),
        })
        seen_ids.add(own_rid)

    for m in st.get("memberships") or []:
        mrid = str(m.get("ring_id") or "").upper()
        mbrk = str(m.get("broker_url") or "")
        if not mrid or not mbrk or mrid in seen_ids:
            continue
        rings.append({
            "kind": "membership",
            "ring_id": mrid,
            "slug": str(m.get("slug") or ""),
            "broker_url": mbrk,
            "tls_mode": str(m.get("tls_mode") or "none"),
            "ca_file": str(m.get("ca_file") or ""),
            "cert_file": str(m.get("cert_file") or ""),
            "key_file": str(m.get("key_file") or ""),
            "assigned_rank": int(m.get("assigned_rank") or 2),
            "master_node": str(m.get("master_node") or ""),
        })
        seen_ids.add(mrid)

    if not rings:
        cid = cluster_id or str(st.get("cluster_id") or "blue-lodge")
        brk = broker or str(st.get("broker") or "127.0.0.1:1883")
        tls = st.get("tls") or {}
        rings.append({
            "kind": "legacy",
            "ring_id": "",
            "slug": cid,
            "broker_url": brk,
            "tls_mode": str(st.get("tls_mode") or "none"),
            "ca_file": str(tls.get("ca_file") or ""),
            "cert_file": str(tls.get("cert_file") or ""),
            "key_file": str(tls.get("key_file") or ""),
            "assigned_rank": 1 if st.get("role") == "coordinator" else 2,
            "master_node": str(st.get("coordinator_id") or ""),
        })
    return rings


def group_rings_by_connection(rings: list[dict[str, Any]]) -> dict[tuple[str, str, str, str, str], list[dict[str, Any]]]:
    """Group rings that share (broker_url, tls_mode, ca_file, cert_file, key_file) onto one mTLS connection."""
    groups: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
    for r in rings:
        key = (
            str(r.get("broker_url") or ""),
            str(r.get("tls_mode") or "none"),
            str(r.get("ca_file") or ""),
            str(r.get("cert_file") or ""),
            str(r.get("key_file") or ""),
        )
        groups.setdefault(key, []).append(r)
    return groups


def _resolve_ring_context(ring_id: str = "", cluster_id: str = "", broker: str = "") -> dict[str, Any]:
    st = swarm_protocol.load_swarm_state()
    if ring_id:
        kind, r = swarm_protocol.find_ring(ring_id)
        if r:
            return {
                "kind": kind,
                "ring_id": str(r.get("ring_id") or "").upper(),
                "slug": str(r.get("slug") or cluster_id or st.get("cluster_id") or "blue-lodge"),
                "broker_url": broker or str(r.get("broker_url") or st.get("broker") or "127.0.0.1:1883"),
                "tls_mode": str(r.get("tls_mode") or st.get("tls_mode") or "none"),
                "ca_file": str(r.get("ca_file") or ""),
                "cert_file": str(r.get("cert_file") or ""),
                "key_file": str(r.get("key_file") or ""),
                "assigned_rank": 1 if kind == "own_ring" else int(r.get("assigned_rank") or 2),
                "master_node": st.get("node_id") if kind == "own_ring" else str(r.get("master_node") or ""),
            }
    active = collect_active_rings(st, cluster_id=cluster_id, broker=broker)
    if cluster_id:
        for r in active:
            if r.get("slug") == cluster_id:
                return r
    return active[0]


def _default_self_addr_and_qos(ring_ctx: dict[str, Any], *, hop_ttl: int | None = None) -> tuple[str, str]:
    st = swarm_protocol.load_swarm_state()
    nfp = str(st.get("node_addr_fp") or swarm_protocol.local_node_addr_fp())
    rid = str(ring_ctx.get("ring_id") or "").upper()
    addr = swarm_protocol.format_addr(rid, nfp) if swarm_protocol.RING_ID_RE.match(rid) else ""
    is_master = ring_ctx.get("kind") == "own_ring"
    tier = "master" if is_master else os.environ.get("LODGE_COMPUTE_CLASS", "full_compute")
    rank = 1 if is_master else int(ring_ctx.get("assigned_rank") or 2)
    flags = swarm_protocol.REL_FLAG_OWN_LODGE if is_master else swarm_protocol.REL_FLAG_SUBORDINATE
    if hop_ttl is None:
        env_ttl = os.environ.get("SWARM_HOP_TTL", "").strip()
        if env_ttl.isdigit():
            hop_ttl = max(0, min(3, int(env_ttl)))
        else:
            hop_ttl = swarm_protocol.DEFAULT_HOP_TTL
    qos = swarm_protocol.encode_qos_tag(tier, rank, flags, hop_ttl)
    return addr, qos


@contextlib.contextmanager
def mosquitto_secure_env(
    tool_name: str,
    broker: str = "",
    *,
    tls_mode: str = "",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
):
    """Create a 0700 XDG_CONFIG_HOME containing a 0600 mosquitto_{pub,sub} options
    file carrying host, port, username, password, and TLS/mTLS paths so secrets
    NEVER appear in process argv."""
    st = swarm_protocol.load_swarm_state()
    host, port = _mqtt_broker_parts(broker or st.get("broker", ""))
    user = os.environ.get("MQTT_USER") or os.environ.get("MQTT_USERNAME") or swarm_protocol.read_secret("MQTT_USER")
    pw = os.environ.get("MQTT_PASS") or os.environ.get("MQTT_PASSWORD") or swarm_protocol.read_secret("MQTT_PASS")

    mode = tls_mode or st.get("tls_mode", "none")
    tls_cfg = st.get("tls") or {}
    ca = ca_file or tls_cfg.get("ca_file") or os.environ.get("MQTT_CA_FILE") or os.environ.get("MQTT_CAFILE", "")
    cert = cert_file or tls_cfg.get("cert_file") or os.environ.get("MQTT_CERT_FILE") or os.environ.get("MQTT_CERTFILE", "")
    key = key_file or tls_cfg.get("key_file") or os.environ.get("MQTT_KEY_FILE") or os.environ.get("MQTT_KEYFILE", "")

    lines = [f"-h {host}", f"-p {port}"]
    if user:
        lines.append(f"-u {user}")
    if pw:
        lines.append(f"-P {pw}")
    if mode in ("tls", "mtls") or ca or cert:
        if ca and os.path.isfile(ca):
            lines.append(f"--cafile {ca}")
        if (mode == "mtls" or (cert and key)) and cert and os.path.isfile(cert):
            lines.append(f"--cert {cert}")
            if key and os.path.isfile(key):
                lines.append(f"--key {key}")

    tmp_dir = tempfile.mkdtemp(prefix="lodge-mqtt-")
    try:
        os.chmod(tmp_dir, 0o700)
        cfg_file = Path(tmp_dir) / tool_name
        fd = os.open(str(cfg_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = tmp_dir
        yield env
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def mqtt_publish_signed(
    topic: str,
    payload_obj: dict[str, Any],
    *,
    cluster_id: str = "",
    broker: str = "",
    retain: bool = False,
    ring_id: str = "",
    addr: str = "",
    qos_tag: str = "",
    tls_mode: str = "",
    ca_file: str = "",
    cert_file: str = "",
    key_file: str = "",
) -> tuple[bool, dict[str, Any]]:
    st = swarm_protocol.load_swarm_state()
    cid = cluster_id or st.get("cluster_id") or "blue-lodge"
    rid = (ring_id or "").strip().upper()
    if not rid and topic.startswith("bl/"):
        parts = topic.split("/")
        if len(parts) >= 3 and swarm_protocol.RING_ID_RE.match(parts[1]):
            rid = parts[1].upper()
    if rid and not (addr and qos_tag):
        rctx = _resolve_ring_context(ring_id=rid, cluster_id=cid, broker=broker)
        # Dialogue/agent_chat frames are bounded by max_thread_messages, turn_index, and
        # daily_turn_budget. Floor hop_ttl >= 1 so an agent_chat emitted inside a
        # SWARM_HOP_TTL=0 delegated/dialogue turn isn't dropped by the peer as hop_ttl_exhausted.
        req_hop = None
        if isinstance(payload_obj, dict) and payload_obj.get("type") == "agent_chat":
            env_ttl = os.environ.get("SWARM_HOP_TTL", "").strip()
            if env_ttl.isdigit() and int(env_ttl) < 1:
                req_hop = 1
        d_addr, d_qos = _default_self_addr_and_qos(rctx, hop_ttl=req_hop)
        addr = addr or d_addr
        qos_tag = qos_tag or d_qos
        broker = broker or rctx.get("broker_url", "")
        tls_mode = tls_mode or rctx.get("tls_mode", "")
        ca_file = ca_file or rctx.get("ca_file", "")
        cert_file = cert_file or rctx.get("cert_file", "")
        key_file = key_file or rctx.get("key_file", "")

    signed = swarm_protocol.sign_frame(
        payload_obj,
        topic=topic,
        cluster_id=cid if not topic.startswith("bl/") else "",
        ring_id=rid,
        addr=addr,
        qos_tag=qos_tag,
    )
    msg = json.dumps(signed, separators=(",", ":"))
    cmd = ["mosquitto_pub", "-t", topic, "-q", "1", "-m", msg]
    if retain:
        cmd.append("-r")
    with mosquitto_secure_env(
        "mosquitto_pub",
        broker=broker,
        tls_mode=tls_mode,
        ca_file=ca_file,
        cert_file=cert_file,
        key_file=key_file,
    ) as env:
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=10)
    return (res.returncode == 0), signed


def _inbox_path() -> Path:
    return swarm_protocol._swarm_dir() / "agent_inbox.jsonl"


def _append_inbox(record: dict[str, Any]) -> None:
    def _op():
        p = _inbox_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")
        os.chmod(p, 0o600)

    swarm_protocol._with_lock("inbox", _op)


def read_inbox(limit: int = 20, since_hlc_ms: int = 0) -> list[dict[str, Any]]:
    p = _inbox_path()
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if since_hlc_ms and int((obj.get("hlc") or {}).get("ms", 0)) <= since_hlc_ms:
                continue
            out.append(obj)
        except Exception:
            continue
    return out[-max(1, min(limit, 200)) :]


def _parse_topic_namespace(topic: str, fallback_cluster: str = "") -> tuple[str, str, str]:
    """Return (mode, id_or_slug, relative_topic) for `bl/<ring_id>/...` or `lodge/swarm/<slug>/...`."""
    if topic.startswith("bl/"):
        parts = topic.split("/", 2)
        if len(parts) == 3 and swarm_protocol.RING_ID_RE.match(parts[1]):
            return "ring", parts[1].upper(), parts[2]
    if topic.startswith("lodge/swarm/"):
        parts = topic.split("/", 3)
        if len(parts) == 4:
            return "legacy", parts[2], parts[3]
    return "legacy", fallback_cluster, topic


def _pick_python_bin() -> str:
    venv_py = LODGE_DIR / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        return str(venv_py)
    return sys.executable or "python3"


def _run_local_web_search(query: str, max_results: int = 5) -> dict[str, Any]:
    """Execute a fast zero-GPU local web search (SearXNG router -> searxng_backend -> Bash DDG fallback)."""
    q = (query or "").strip()[:400]
    n = max(1, min(int(max_results or 5), 10))
    if not q:
        return {"ok": False, "error": "empty_query", "results": [], "formatted": ""}
    py = _pick_python_bin()
    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(swarm_protocol._george_dir())

    # 1. Preferred: search_router.py (cache -> SearXNG -> Brave -> DDG)
    router = LODGE_DIR / "lib" / "tools" / "search_router.py"
    if router.is_file():
        try:
            r = subprocess.run(
                [py, str(router), "search", "--query", q, "--category", "general",
                 "--max-results", str(n), "--caller", "swarm", "--format", "json"],
                env=env, capture_output=True, text=True, check=False, timeout=20,
            )
            if r.returncode == 0 and r.stdout.strip():
                doc = json.loads(r.stdout)
                hits = doc.get("results") or []
                if hits:
                    compact = [
                        {
                            "title": str(h.get("title") or "")[:180],
                            "url": str(h.get("url") or "")[:400],
                            "snippet": str(h.get("content") or h.get("snippet") or "")[:360],
                            "engine": str(h.get("engine") or h.get("provider") or doc.get("provider") or "search"),
                        }
                        for h in hits[:n]
                    ]
                    lines = [
                        f"[{i}] {h['title']} [{h['engine']}]\n    {h['url']}\n    {h['snippet']}"
                        for i, h in enumerate(compact, 1)
                    ]
                    return {
                        "ok": True,
                        "provider": str(doc.get("provider") or "router"),
                        "count": len(compact),
                        "results": compact,
                        "formatted": "\n\n".join(lines)[:12000],
                    }
                # search_router.py already tried SearXNG -> Brave -> DDG cleanly; return fast
                # instead of burning another 40s in redundant fallbacks and timing out the 30s caller.
                return {
                    "ok": False,
                    "error": "no_search_results",
                    "provider": str(doc.get("provider") or "search_router"),
                    "count": 0,
                    "results": [],
                    "formatted": "",
                }
        except Exception:
            pass

    # 2. Fallback: searxng_backend.py directly
    sx = LODGE_DIR / "lib" / "tools" / "searxng_backend.py"
    if sx.is_file():
        try:
            r = subprocess.run(
                [py, str(sx), "search", "--query", q, "--max-results", str(n), "--format", "json"],
                env=env, capture_output=True, text=True, check=False, timeout=18,
            )
            if r.returncode == 0 and r.stdout.strip():
                hits = json.loads(r.stdout)
                if isinstance(hits, list) and hits:
                    compact = [
                        {
                            "title": str(h.get("title") or "")[:180],
                            "url": str(h.get("url") or "")[:400],
                            "snippet": str(h.get("content") or "")[:360],
                            "engine": str(h.get("engine") or "searxng"),
                        }
                        for h in hits[:n]
                    ]
                    lines = [
                        f"[{i}] {h['title']} [{h['engine']}]\n    {h['url']}\n    {h['snippet']}"
                        for i, h in enumerate(compact, 1)
                    ]
                    return {
                        "ok": True,
                        "provider": "searxng",
                        "count": len(compact),
                        "results": compact,
                        "formatted": "\n\n".join(lines)[:12000],
                    }
        except Exception:
            pass

    # 3. Mobile / partial checkout fallback: Bash web_search (DuckDuckGo curl)
    web_sh = LODGE_DIR / "lib" / "comms" / "web.sh"
    if web_sh.is_file():
        try:
            b_env = dict(env)
            b_env["SWARM_SEARCH_QUERY"] = q
            b_env["SWARM_SEARCH_COUNT"] = str(n)
            r = subprocess.run(
                ["bash", "-c", 'source "$LODGE_DIR/lib/comms/web.sh" >/dev/null 2>&1 && web_search "$SWARM_SEARCH_QUERY" "$SWARM_SEARCH_COUNT"'],
                env=b_env, capture_output=True, text=True, check=False, timeout=22,
            )
            txt = (r.stdout or "").strip()
            if r.returncode == 0 and txt:
                return {
                    "ok": True,
                    "provider": "web_sh",
                    "count": len([ln for ln in txt.splitlines() if ln.strip().startswith("[")]),
                    "results": [],
                    "formatted": txt[:12000],
                }
        except Exception:
            pass

    return {"ok": False, "error": "no_search_results", "results": [], "formatted": ""}


def _post_discord_channel(channel_id: str, message: str) -> tuple[bool, str]:
    """Post a delegated task answer to a validated numeric Discord channel ID via lib/comms/social.sh."""
    ch = (channel_id or "").strip()
    if not DISCORD_CHANNEL_ID_RE.fullmatch(ch):
        return False, "invalid_discord_channel_id"
    msg = (message or "").strip()
    if not msg:
        return False, "empty_message"
    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(swarm_protocol._george_dir())
    env["SWARM_DISCORD_CH"] = ch
    env["SWARM_DISCORD_MSG"] = msg[:6000]
    try:
        r = subprocess.run(
            [
                "bash", "-c",
                'source "$LODGE_DIR/lib/comms/social.sh" >/dev/null 2>&1 && discord_send "$SWARM_DISCORD_CH" "$SWARM_DISCORD_MSG"',
            ],
            env=env, capture_output=True, text=True, check=False, timeout=25,
        )
        if r.returncode == 0:
            return True, ""
        err = (r.stderr or r.stdout or "discord_send_failed").strip()[:240]
        return False, err
    except Exception as exc:
        return False, str(exc)[:240]


GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,80}$")


def _valid_git_ref(val: str) -> bool:
    s = (val or "").strip()
    if not s or not GIT_REF_RE.fullmatch(s):
        return False
    if s.startswith("-") or ".." in s or s.startswith("/") or s.endswith("/"):
        return False
    return True


def _schedule_detached_daemon_restart(delay_sec: float = 2.0) -> bool:
    """Spawn a detached setsid helper that restarts swarm_daemon after delay_sec so the reply flushes cleanly."""
    if os.environ.get("SWARM_TEST_NO_RESTART") == "1":
        return False
    old_pid = os.getpid()
    py_bin = sys.executable or "python3"
    daemon_script = str(LODGE_DIR / "lib" / "agents" / "swarm_daemon.py")
    gdir = swarm_protocol._george_dir()
    log_file = str(gdir / "swarm" / "daemon.log")
    helper = (
        "import os, signal, subprocess, sys, time\n"
        "old_pid = int(sys.argv[1]); delay = float(sys.argv[2]); py_bin = sys.argv[3]; script = sys.argv[4]; logf = sys.argv[5]\n"
        "time.sleep(max(0.5, delay))\n"
        "try:\n"
        "    os.kill(old_pid, signal.SIGTERM)\n"
        "except ProcessLookupError:\n"
        "    pass\n"
        "for _ in range(30):\n"
        "    try:\n"
        "        os.kill(old_pid, 0)\n"
        "        time.sleep(0.1)\n"
        "    except ProcessLookupError:\n"
        "        break\n"
        "with open(logf, 'ab') as lf:\n"
        "    subprocess.Popen([py_bin, '-u', script, 'serve'], stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)\n"
    )
    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(gdir)
    try:
        subprocess.Popen(
            [py_bin, "-c", helper, str(old_pid), str(delay_sec), py_bin, daemon_script, log_file],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except Exception as exc:
        _log_daemon(f"WARN detached restart schedule failed: {exc}")
        return False


def _github_https_url_from_remote(raw_url: str) -> str:
    """Convert a github.com SSH or HTTPS remote URL into a clean HTTPS fetch URL; return '' for non-GitHub hosts."""
    u = (raw_url or "").strip()
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/|https://(?:[^/@]+@)?github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", u)
    if not m:
        return ""
    return f"https://github.com/{m.group(1)}.git"


def init_deploy_key(*, force: bool = False) -> dict[str, Any]:
    """Generate a dedicated passphrase-less ed25519 read-only deploy keypair at .george/swarm/deploy_key (0600)."""
    gdir = swarm_protocol._george_dir()
    sw_dir = gdir / "swarm"
    sw_dir.mkdir(parents=True, exist_ok=True)
    key_path = sw_dir / "deploy_key"
    pub_path = sw_dir / "deploy_key.pub"
    if key_path.is_file() and pub_path.is_file() and not force:
        os.chmod(key_path, 0o600)
        return {
            "ok": True,
            "status": "existing",
            "key_path": str(key_path),
            "pub_path": str(pub_path),
            "public_key": pub_path.read_text(encoding="utf-8", errors="replace").strip(),
        }
    if force:
        key_path.unlink(missing_ok=True)
        pub_path.unlink(missing_ok=True)
    node_id = swarm_protocol._local_node_id()
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        return {
            "ok": False,
            "error": "ssh_keygen_not_found",
            "detail": "openssh-client (ssh-keygen) is not installed on this host; provision the deploy key on an operator workstation or install openssh-client.",
        }
    try:
        r = subprocess.run(
            [keygen, "-t", "ed25519", "-N", "", "-C", f"blue-lodge-readonly-deploy-{node_id}", "-f", str(key_path)],
            capture_output=True, text=True, check=False, timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "error": "ssh_keygen_failed", "detail": str(exc).strip()[:300]}
    if r.returncode != 0 or not key_path.is_file() or not pub_path.is_file():
        return {"ok": False, "error": "ssh_keygen_failed", "detail": (r.stderr or r.stdout or "").strip()[:300]}
    os.chmod(key_path, 0o600)
    os.chmod(pub_path, 0o644)
    return {
        "ok": True,
        "status": "created",
        "key_path": str(key_path),
        "pub_path": str(pub_path),
        "public_key": pub_path.read_text(encoding="utf-8", errors="replace").strip(),
        "instructions": "Add this public key under GitHub Repo -> Settings -> Deploy keys (LEAVE 'Allow write access' UNCHECKED for read-only safety).",
    }
def _run_local_code_sync(
    *,
    remote: str = "origin",
    branch: str = "develop",
    restart_daemon: bool = True,
) -> dict[str, Any]:
    """Safely fast-forward sync this node's repository if working tree has no dirty tracked files."""
    import shlex
    import shutil
    import tempfile

    rem = (remote or "origin").strip()
    br = (branch or "develop").strip()
    if not _valid_git_ref(rem) or not _valid_git_ref(br):
        return {"ok": False, "error": "invalid_git_ref"}

    repo_dir = str(LODGE_DIR)
    gdir = swarm_protocol._george_dir()

    def _git(*args: str, timeout: int = 30, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            ["git", "-c", f"safe.directory={repo_dir}", "-C", repo_dir, *args],
            env=env, capture_output=True, text=True, check=False, timeout=timeout,
        )

    r_sha = _git("rev-parse", "--short", "HEAD")
    old_sha = (r_sha.stdout or "").strip() if r_sha.returncode == 0 else ""
    r_br = _git("rev-parse", "--abbrev-ref", "HEAD")
    cur_branch = (r_br.stdout or "").strip() if r_br.returncode == 0 else ""

    # Refuse to clobber dirty tracked WIP (untracked scratch files are ignored)
    r_st = _git("status", "--porcelain", "--untracked-files=no")
    if r_st.returncode != 0:
        return {"ok": False, "error": "git_status_failed", "old_sha": old_sha, "detail": (r_st.stderr or "").strip()[:300]}
    dirty_lines = [ln for ln in (r_st.stdout or "").splitlines() if ln.strip()]
    if dirty_lines:
        return {
            "ok": False,
            "error": "dirty_working_tree",
            "old_sha": old_sha,
            "branch": cur_branch,
            "dirty_files": dirty_lines[:20],
            "output": f"Refused code_sync: working tree has {len(dirty_lines)} dirty tracked file(s): {', '.join(dirty_lines[:5])}",
        }

    # Fetch strategy:
    # 1) Dedicated read-only deploy key (.george/swarm/deploy_key, copied to ephemeral 0600 tmp for uid-safe ssh)
    # 2) Default git fetch (works for local/bare/agent-forwarded remotes)
    # 3) Read-only GitHub PAT fallback (GITHUB_READ_TOKEN / GITHUB_TOKEN in .george/keys.conf via ephemeral GIT_ASKPASS)
    auth_method = "default"
    r_fetch: subprocess.CompletedProcess | None = None
    tmp_auth_dir = ""
    try:
        key_src_env = os.environ.get("SWARM_DEPLOY_KEY_PATH", "").strip()
        key_src = Path(key_src_env) if key_src_env else (gdir / "swarm" / "deploy_key")
        if key_src.is_file():
            tmp_auth_dir = tempfile.mkdtemp(prefix="swarm_git_auth_")
            os.chmod(tmp_auth_dir, 0o700)
            tmp_key = os.path.join(tmp_auth_dir, "deploy_key")
            shutil.copyfile(str(key_src), tmp_key)
            os.chmod(tmp_key, 0o600)
            kh_file = gdir / "swarm" / "known_hosts"
            kh_file.parent.mkdir(parents=True, exist_ok=True)
            ssh_cmd = (
                f"ssh -F /dev/null -i {shlex.quote(tmp_key)} "
                f"-o IdentitiesOnly=yes -o BatchMode=yes "
                f"-o StrictHostKeyChecking=accept-new "
                f"-o UserKnownHostsFile={shlex.quote(str(kh_file))}"
            )
            r_fetch = _git("fetch", rem, br, timeout=45, env_extra={"GIT_SSH_COMMAND": ssh_cmd})
            auth_method = "deploy_key"
        else:
            r_fetch = _git("fetch", rem, br, timeout=45)

        if r_fetch.returncode != 0:
            gh_tok = swarm_protocol.read_secret("GITHUB_READ_TOKEN") or swarm_protocol.read_secret("GITHUB_TOKEN")
            r_url = _git("remote", "get-url", rem)
            https_url = _github_https_url_from_remote((r_url.stdout or "").strip()) if r_url.returncode == 0 else ""
            if gh_tok and https_url:
                if not tmp_auth_dir:
                    tmp_auth_dir = tempfile.mkdtemp(prefix="swarm_git_auth_")
                    os.chmod(tmp_auth_dir, 0o700)
                askpass = os.path.join(tmp_auth_dir, "askpass.sh")
                with open(askpass, "w", encoding="utf-8") as af:
                    af.write(
                        "#!/bin/sh\n"
                        "case \"$1\" in\n"
                        "  *Username*) printf '%s\\n' 'x-access-token' ;;\n"
                        "  *) printf '%s\\n' \"$_SWARM_GH_TOK\" ;;\n"
                        "esac\n"
                    )
                os.chmod(askpass, 0o700)
                r_fetch = _git(
                    "fetch", https_url, f"+refs/heads/{br}:refs/remotes/{rem}/{br}",
                    timeout=45,
                    env_extra={"GIT_ASKPASS": askpass, "SSH_ASKPASS": askpass, "_SWARM_GH_TOK": gh_tok},
                )
                auth_method = "https_token"
    finally:
        if tmp_auth_dir:
            shutil.rmtree(tmp_auth_dir, ignore_errors=True)

    if r_fetch is None or r_fetch.returncode != 0:
        err_txt = ((r_fetch.stderr or r_fetch.stdout) if r_fetch else "fetch_failed").strip()[:400]
        if "Host key verification failed" in err_txt or "Permission denied (publickey)" in err_txt:
            err_txt += " (Hint: run 'swarm_daemon.py init-deploy-key' and add .george/swarm/deploy_key.pub as a read-only GitHub Deploy Key, or set GITHUB_READ_TOKEN in .george/keys.conf)"
        return {
            "ok": False,
            "error": "git_fetch_failed",
            "auth_method": auth_method,
            "old_sha": old_sha,
            "branch": cur_branch,
            "detail": err_txt,
        }

    target_ref = f"{rem}/{br}"
    merge_strategy = "ff-only"
    r_ff = _git("merge", "--ff-only", target_ref, timeout=30)
    if r_ff.returncode != 0:
        # On per-node ecotype/* branches with clean tracked working trees, allow a clean
        # conflict-checked 3-way merge of develop (aborting immediately on any conflict)
        # so ecotype-local commits never block fleet code_sync.
        if cur_branch.startswith("ecotype/"):
            r_m = _git("merge", "--no-edit", "-m", f"Sync {target_ref} into {cur_branch}", target_ref, timeout=30)
            if r_m.returncode != 0:
                _git("merge", "--abort", timeout=15)
                return {
                    "ok": False,
                    "error": "merge_conflict",
                    "old_sha": old_sha,
                    "branch": cur_branch,
                    "target_ref": target_ref,
                    "detail": (r_m.stderr or r_m.stdout or "").strip()[:400],
                }
            merge_strategy = "merge"
        else:
            return {
                "ok": False,
                "error": "ff_only_failed",
                "old_sha": old_sha,
                "branch": cur_branch,
                "target_ref": target_ref,
                "detail": (r_ff.stderr or r_ff.stdout or "").strip()[:400],
            }

    r_new = _git("rev-parse", "--short", "HEAD")
    new_sha = (r_new.stdout or "").strip() if r_new.returncode == 0 else old_sha
    updated = bool(old_sha and new_sha and new_sha != old_sha)

    # Keep local tracking branch (e.g. refs/heads/develop on ecotype/* nodes) and any
    # local Gitea forge remote strictly fast-forwarded so remediation worktrees never
    # branch off a stale local/gitea `develop` ref.
    local_ref_synced = False
    gitea_mirrored = False
    if cur_branch and cur_branch != br:
        r_ff_local = _git("fetch", ".", f"{target_ref}:refs/heads/{br}", timeout=15)
        local_ref_synced = (r_ff_local.returncode == 0)
    if rem != "gitea":
        r_has_gitea = _git("remote", "get-url", "gitea", timeout=5)
        if r_has_gitea.returncode == 0 and (r_has_gitea.stdout or "").strip():
            push_specs = [f"refs/heads/{br}:refs/heads/{br}"]
            if cur_branch and cur_branch != br and cur_branch != "HEAD":
                push_specs.append(f"refs/heads/{cur_branch}:refs/heads/{cur_branch}")
            r_gpush = _git(
                "push", "--no-verify", "gitea", *push_specs,
                timeout=15,
                env_extra={"SKIP_PREPUSH_TESTS": "1", "LODGE_MIRRORING_PUSH": "1"},
            )
            gitea_mirrored = (r_gpush.returncode == 0)

    # Clear cached merged_tools.json so newly synced native tool schemas take effect immediately
    cache_cleared = False
    for rel_cache in ("cache/merged_tools.json", "cached/merged_tools.json"):
        cf = gdir / rel_cache
        if cf.is_file():
            try:
                cf.unlink()
                cache_cleared = True
            except Exception:
                pass

    web_rebuild = False
    if updated:
        r_diff = _git("diff", "--name-only", f"{old_sha}..{new_sha}")
        if r_diff.returncode == 0:
            changed = [ln.strip() for ln in (r_diff.stdout or "").splitlines() if ln.strip()]
            web_rebuild = any(p.startswith("web/src/") or p == "web/Cargo.toml" for p in changed)

    restarting = bool(restart_daemon)
    summary_msg = (
        f"Synced {cur_branch} ({target_ref}): {old_sha} -> {new_sha}"
        + (" (updated)" if updated else " (already up to date)")
        + (" · cache cleared" if cache_cleared else "")
        + (" · daemon restarting in 2s" if restarting else "")
        + (" · web Rust binary rebuild recommended" if web_rebuild else "")
    )
    return {
        "ok": True,
        "auth_method": auth_method,
        "old_sha": old_sha,
        "new_sha": new_sha,
        "updated": updated,
        "branch": cur_branch,
        "target_ref": target_ref,
        "cache_cleared": cache_cleared,
        "web_rebuild_recommended": web_rebuild,
        "restarting": restarting,
        "output": summary_msg,
        "summary": summary_msg,
    }


def _pending_tasks_path() -> Path:
    return swarm_protocol._swarm_dir() / "pending_tasks.json"


def _task_results_dir() -> Path:
    d = swarm_protocol._swarm_dir() / "task_results"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _orphan_results_path() -> Path:
    return swarm_protocol._swarm_dir() / "orphan_results.jsonl"


def _is_daemon_running() -> bool:
    """Return True if a local swarm_daemon.py serve process is currently alive."""
    pid_f = swarm_protocol._swarm_dir() / "daemon.pid"
    if not pid_f.is_file():
        return False
    try:
        pid = int(pid_f.read_text(encoding="utf-8", errors="ignore").strip())
        if pid <= 1:
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _validate_session_dir(session_dir: str) -> str:
    s = (session_dir or "").strip()
    if not s:
        return ""
    try:
        p = Path(s).resolve()
        if not p.is_dir():
            return ""
        return str(p)
    except Exception:
        return ""


def register_pending_task(
    *,
    task_id: str,
    kind: str,
    peer: str,
    ring_id: str,
    caller_session_dir: str = "",
    objective: str = "",
    reply_channel: str = "",
    delivery_mode: str = "backchannel",
    workload_class: str = "",
    timeout_sec: int = 600,
    execution_class: str = "serial_wait",
    stall_timeout_sec: int = DEFAULT_STALL_TIMEOUT_SEC,
    max_wall_sec: int = DEFAULT_SERIAL_MAX_WALL_SEC,
) -> dict[str, Any]:
    """Record a newly dispatched outbound swarm task promise in pending_tasks.json."""
    now_ts = int(time.time())
    clean_sdir = _validate_session_dir(caller_session_dir)
    ec = execution_class if execution_class in VALID_EXECUTION_CLASSES else "serial_wait"
    dmode = "peer_discord" if delivery_mode == "peer_discord" else "backchannel"

    def _op() -> dict[str, Any]:
        doc = swarm_protocol._read_json(_pending_tasks_path(), {"tasks": {}})
        tasks = doc.setdefault("tasks", {})
        # Prune old completed/failed entries > 24h and cap map to 200 entries
        cutoff = now_ts - 86400
        for tid in list(tasks.keys()):
            t = tasks[tid]
            if t.get("status") != "running" and int(t.get("completed_at") or t.get("dispatched_at") or 0) < cutoff:
                tasks.pop(tid, None)
        if len(tasks) >= 200:
            oldest = sorted(tasks.items(), key=lambda kv: int(kv[1].get("dispatched_at") or 0))[: len(tasks) - 180]
            for tid, _ in oldest:
                tasks.pop(tid, None)
        rec = {
            "task_id": task_id,
            "kind": kind,
            "peer": peer,
            "ring_id": ring_id,
            "caller_session_dir": clean_sdir,
            "objective_preview": (objective or "")[:240],
            "reply_channel": reply_channel,
            "origin_reply_channel": reply_channel if dmode == "backchannel" else "",
            "delivery_mode": dmode,
            "workload_class": workload_class,
            "dispatched_at": now_ts,
            "timeout_sec": int(timeout_sec or 600),
            "execution_class": ec,
            "stall_timeout_sec": int(stall_timeout_sec or DEFAULT_STALL_TIMEOUT_SEC),
            "max_wall_sec": int(max_wall_sec or DEFAULT_SERIAL_MAX_WALL_SEC),
            "status": "running",
            "delivery": "",
        }
        tasks[task_id] = rec
        swarm_protocol._atomic_write_json(_pending_tasks_path(), doc)
        return rec

    return swarm_protocol._with_lock("pending_tasks", _op)


def _encode_backchannel_output(text: str, *, max_bytes: int = 49152) -> dict[str, Any]:
    """Encode deliverable up to 48KB over signed mTLS MQTT (transparent gzip+b64 above 12KB)."""
    raw_str = str(text or "")
    raw_bytes = raw_str.encode("utf-8", errors="replace")
    if len(raw_bytes) > max_bytes:
        raw_bytes = raw_bytes[:max_bytes]
        raw_str = raw_bytes.decode("utf-8", errors="ignore")
    sha = hashlib.sha256(raw_str.encode("utf-8")).hexdigest()
    if len(raw_str) <= 12000:
        return {
            "output": raw_str,
            "output_encoding": "plain",
            "output_sha256": sha,
        }
    comp = gzip.compress(raw_str.encode("utf-8"), compresslevel=6)
    return {
        "output": raw_str[:4000],
        "output_encoding": "gzip+b64",
        "output_b64": base64.b64encode(comp).decode("ascii"),
        "output_sha256": sha,
    }


def _decode_backchannel_output(frame: dict[str, Any]) -> tuple[str, bool]:
    """Decode plain or gzip+b64 deliverable and verify optional output_sha256 integrity."""
    enc = str(frame.get("output_encoding") or "plain").strip().lower()
    expected_sha = str(frame.get("output_sha256") or "").strip().lower()
    if enc == "gzip+b64" and frame.get("output_b64"):
        try:
            comp = base64.b64decode(str(frame["output_b64"]).encode("ascii"), validate=True)
            raw = gzip.decompress(comp)
            if len(raw) > 131072:
                raw = raw[:131072]
            decoded = raw.decode("utf-8", errors="replace")
            if expected_sha:
                actual = hashlib.sha256(decoded.encode("utf-8")).hexdigest()
                if actual != expected_sha:
                    return str(frame.get("output") or ""), False
            return decoded, True
        except Exception:
            return str(frame.get("output") or ""), False
    plain = str(frame.get("output") or "")
    if expected_sha and plain:
        actual = hashlib.sha256(plain.encode("utf-8")).hexdigest()
        return plain, (actual == expected_sha)
    return plain, True


def _persist_task_artifact(task_id: str, output: str) -> str:
    """Atomically save full backchannel deliverable to .george/runs/swarm_task_<id>/final_reply.md (0600)."""
    if not output or not TASK_ID_RE.fullmatch(task_id):
        return ""
    run_dir = swarm_protocol._george_dir() / "runs" / f"swarm_task_{task_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    dest = run_dir / "final_reply.md"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(run_dir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(output)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest)
        return str(dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return ""


def _post_discord_chunked(channel_id: str, header: str, body: str, *, poster_fn=None) -> tuple[bool, str]:
    """Post a markdown deliverable to the originating node's local Discord channel (<=1900 char chunks)."""
    fn = poster_fn or _post_discord_channel
    full = (header + body).strip()
    if not full:
        return False, "empty_message"
    chunks: list[str] = []
    cur = full
    while cur:
        if len(cur) <= 1900:
            chunks.append(cur)
            break
        cut = cur.rfind("\n", 0, 1900)
        if cut < 400:
            cut = 1900
        chunks.append(cur[:cut].rstrip())
        cur = cur[cut:].lstrip()
    last_err = ""
    posted_any = False
    for ch in chunks[:6]:
        ok, err = fn(channel_id, ch)
        if ok:
            posted_any = True
        else:
            last_err = err
            break
    return posted_any, last_err


def _normalize_task_result_frame(task_id: str, frame: dict[str, Any], *, peer: str = "", ring_id: str = "", kind: str = "") -> dict[str, Any]:
    ok_flag = bool(frame.get("ok"))
    raw_status = str(frame.get("status") or "").strip().lower()
    if raw_status not in ("completed", "yielded_to_origin", "stalled", "failed"):
        raw_status = "completed" if ok_flag else "failed"
    raw_ec = str(frame.get("execution_class") or "").strip().lower()
    decoded_out, sha_ok = _decode_backchannel_output(frame)
    return {
        "ok": ok_flag,
        "status": raw_status,
        "execution_class": raw_ec if raw_ec in VALID_EXECUTION_CLASSES else "",
        "task_id": task_id,
        "kind": str(frame.get("kind") or kind or "react_task"),
        "peer": peer or str(frame.get("executor") or frame.get("sender") or ""),
        "executor": str(frame.get("executor") or frame.get("sender") or peer or ""),
        "ring_id": ring_id or str(frame.get("ring_id") or ""),
        "elapsed_ms": frame.get("elapsed_ms"),
        "provider": frame.get("provider"),
        "count": frame.get("count"),
        "results": frame.get("results"),
        "output": decoded_out,
        "output_sha256": str(frame.get("output_sha256") or ""),
        "output_integrity_ok": sha_ok,
        "delivery_mode": str(frame.get("delivery_mode") or "backchannel"),
        "summary": str(frame.get("summary") or ""),
        "resume_checkpoint": str(frame.get("resume_checkpoint") or "")[:4000],
        "reply_channel": str(frame.get("reply_channel") or ""),
        "discord_posted": bool(frame.get("discord_posted", False)),
        "discord_error": str(frame.get("discord_error") or ""),
        "old_sha": str(frame.get("old_sha") or ""),
        "new_sha": str(frame.get("new_sha") or ""),
        "updated": bool(frame.get("updated", False)),
        "branch": str(frame.get("branch") or ""),
        "cache_cleared": bool(frame.get("cache_cleared", False)),
        "restarting": bool(frame.get("restarting", False)),
        "web_rebuild_recommended": bool(frame.get("web_rebuild_recommended", False)),
        "dirty_files": frame.get("dirty_files"),
        "detail": str(frame.get("detail") or ""),
        "error": str(frame.get("error") or ""),
        "received_at": int(time.time()),
    }


def record_task_result(
    task_id: str,
    result_obj: dict[str, Any],
    *,
    from_daemon: bool = False,
    origin_discord_poster=None,
) -> dict[str, Any]:
    """Persist verified task/result + backchannel artifact atomically, perform origin-owned Discord delivery, and wake callers."""
    if not TASK_ID_RE.fullmatch(task_id):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    now_ts = int(time.time())
    res_status = str(result_obj.get("status") or "").strip().lower()
    if res_status not in ("completed", "yielded_to_origin", "stalled", "failed"):
        res_status = "completed" if result_obj.get("ok") else "failed"
    result_obj = dict(result_obj)
    result_obj["status"] = res_status

    # Always persist full markdown artifact locally on the originating node (0600 atomic write)
    out_text = str(result_obj.get("output") or "")
    art_path = _persist_task_artifact(task_id, out_text) if out_text else ""
    if art_path:
        result_obj["artifact_path"] = art_path

    res_path = _task_results_dir() / f"{task_id}.json"
    swarm_protocol._atomic_write_json(res_path, result_obj)

    meta_holder: dict[str, Any] = {}

    def _op() -> dict[str, Any]:
        doc = swarm_protocol._read_json(_pending_tasks_path(), {"tasks": {}})
        tasks = doc.setdefault("tasks", {})
        rec = tasks.get(task_id) or {
            "task_id": task_id,
            "kind": result_obj.get("kind", "react_task"),
            "peer": result_obj.get("executor") or result_obj.get("peer") or "",
            "ring_id": result_obj.get("ring_id") or "",
            "caller_session_dir": "",
            "dispatched_at": now_ts,
            "timeout_sec": 600,
        }
        already_delivered = bool(rec.get("delivery"))
        rec["status"] = res_status
        if result_obj.get("execution_class"):
            rec["execution_class"] = result_obj["execution_class"]
        rec["completed_at"] = now_ts
        rec["elapsed_ms"] = result_obj.get("elapsed_ms")
        rec["executor"] = result_obj.get("executor") or rec.get("peer") or ""
        rec["summary"] = str(result_obj.get("summary") or result_obj.get("error") or "")[:300]
        rec["error"] = str(result_obj.get("error") or "")
        rec["discord_posted"] = bool(result_obj.get("discord_posted", False))
        rec["result_path"] = str(res_path)
        if art_path:
            rec["artifact_path"] = art_path
        meta_holder["rec"] = dict(rec)
        meta_holder["already_delivered"] = already_delivered
        tasks[task_id] = rec
        swarm_protocol._atomic_write_json(_pending_tasks_path(), doc)
        return rec

    swarm_protocol._with_lock("pending_tasks", _op)

    # Origin-Owned Discord Delivery: when executing peer returned over backchannel without
    # posting to a foreign Discord server, the originating node posts locally using its OWN bot!
    rec_snap = meta_holder.get("rec") or {}
    origin_ch = str(rec_snap.get("origin_reply_channel") or "").strip()
    if (
        origin_ch
        and result_obj.get("ok")
        and out_text
        and not result_obj.get("discord_posted")
        and not meta_holder.get("already_delivered")
    ):
        exec_n = str(result_obj.get("executor") or rec_snap.get("peer") or "peer")
        hdr = f"**[Swarm Offload · `{exec_n}` → `{swarm_protocol._local_node_id()}` · `{task_id}`]**\n"
        d_ok, d_err = _post_discord_chunked(origin_ch, hdr, out_text, poster_fn=origin_discord_poster)
        result_obj["discord_posted"] = d_ok
        result_obj["discord_error"] = d_err
        result_obj["origin_delivered_discord"] = d_ok
        swarm_protocol._atomic_write_json(res_path, result_obj)
        def _mark_origin_disc() -> None:
            d = swarm_protocol._read_json(_pending_tasks_path(), {"tasks": {}})
            t = (d.get("tasks") or {}).get(task_id)
            if t is not None:
                t["discord_posted"] = d_ok
                if d_ok:
                    t["delivery"] = "origin_discord_delivered"
                swarm_protocol._atomic_write_json(_pending_tasks_path(), d)
        swarm_protocol._with_lock("pending_tasks", _mark_origin_disc)
        if d_ok:
            meta_holder["rec"]["delivery"] = "origin_discord_delivered"
            meta_holder["already_delivered"] = True

    delivery = str(meta_holder.get("rec", {}).get("delivery") or "")
    wake_state = ""
    if from_daemon and not meta_holder.get("already_delivered"):
        rec = meta_holder["rec"]
        caller_sdir = str(rec.get("caller_session_dir") or "").strip()
        kind = str(result_obj.get("kind") or rec.get("kind") or "")
        session_alive = bool(caller_sdir and Path(caller_sdir).is_dir() and not (Path(caller_sdir) / ".done").exists())

        if session_alive:
            inbox_f = Path(caller_sdir) / ".swarm_results_inbox.jsonl"
            compact_line = json.dumps({
                "task_id": task_id,
                "ok": bool(result_obj.get("ok")),
                "status": res_status,
                "execution_class": result_obj.get("execution_class") or rec.get("execution_class") or "",
                "kind": kind,
                "executor": result_obj.get("executor") or "",
                "ring_id": result_obj.get("ring_id") or "",
                "elapsed_ms": result_obj.get("elapsed_ms"),
                "reply_channel": result_obj.get("reply_channel") or "",
                "discord_posted": bool(result_obj.get("discord_posted", False)),
                "summary": str(result_obj.get("summary") or "")[:400],
                "output": str(result_obj.get("output") or "")[:4000],
                "resume_checkpoint": str(result_obj.get("resume_checkpoint") or "")[:3000],
                "error": str(result_obj.get("error") or ""),
                "result_path": str(res_path),
                "received_at": now_ts,
            }, separators=(",", ":"))
            def _append_session_inbox() -> None:
                with open(inbox_f, "a", encoding="utf-8") as fh:
                    fh.write(compact_line + "\n")
                os.chmod(inbox_f, 0o600)
            swarm_protocol._with_lock(f"sess_inbox_{task_id[:16]}", _append_session_inbox)
            delivery = "injected_active_session"
        elif kind == "react_task" and (res_status == "yielded_to_origin" or caller_sdir or rec.get("objective_preview")):
            # Caller session already finished or wasn't live -> record in orphan_results.jsonl,
            # enqueue in agent_inbox.jsonl, AND trigger the DialogueWakeManager so the originating
            # node automatically re-awakens to resume/take over a yielded task or process an orphan result!
            is_failback = (res_status == "yielded_to_origin")
            orphan_rec = {
                "received_at": now_ts,
                "task_id": task_id,
                "kind": kind,
                "ok": bool(result_obj.get("ok")),
                "status": res_status,
                "execution_class": result_obj.get("execution_class") or rec.get("execution_class") or "",
                "executor": result_obj.get("executor") or "",
                "ring_id": result_obj.get("ring_id") or "",
                "objective_preview": rec.get("objective_preview", ""),
                "reply_channel": result_obj.get("reply_channel") or rec.get("reply_channel") or "",
                "discord_posted": bool(result_obj.get("discord_posted", False)),
                "summary": str(result_obj.get("summary") or "")[:400],
                "output": str(result_obj.get("output") or "")[:4000],
                "resume_checkpoint": str(result_obj.get("resume_checkpoint") or "")[:3000],
                "error": str(result_obj.get("error") or ""),
                "result_path": str(res_path),
            }
            def _append_orphan() -> None:
                op = _orphan_results_path()
                op.parent.mkdir(parents=True, exist_ok=True)
                with open(op, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(orphan_rec, separators=(",", ":")) + "\n")
                os.chmod(op, 0o600)
            swarm_protocol._with_lock("orphan_results", _append_orphan)
            self_node = swarm_protocol._local_node_id()
            exec_node = str(result_obj.get("executor") or rec.get("peer") or "peer")
            rid = str(result_obj.get("ring_id") or rec.get("ring_id") or "")
            topic = f"bl/{rid}/task/result/{self_node}/{task_id}"
            topic_tag = "task_failback" if is_failback else "orphan_task_result"
            if is_failback:
                ckpt_str = str(result_obj.get("resume_checkpoint") or "").strip()
                msg_body = (
                    f"[SWARM FAILBACK — TAKE OVER TASK · task_id={task_id} · status=yielded_to_origin · "
                    f"executor={exec_node} · reason={result_obj.get('error') or 'executor_busy'}]\n"
                    f"Executor {exec_node} yielded this task back because a higher-priority task is active on its GPU. "
                    f"Take over and complete the objective locally (or re-route to another idle peer).\n"
                    f"Objective: {rec.get('objective_preview', '')}"
                )
                if ckpt_str:
                    msg_body += f"\n\nPartial Executor Checkpoint:\n{ckpt_str[:2500]}"
            else:
                msg_body = (
                    f"[Orphaned Async Swarm Result · task_id={task_id} · status={res_status} · ok={result_obj.get('ok')} · "
                    f"executor={exec_node}]\n"
                    f"Objective: {rec.get('objective_preview', '')}\n"
                    f"Output:\n{str(result_obj.get('output') or result_obj.get('error') or '')[:3000]}"
                )
            wake_frame = {
                "sender": exec_node,
                "to": self_node,
                "agent": "swarm_failback_handoff" if is_failback else "swarm_promise_orphan",
                "thread_id": f"tsk_{task_id}",
                "turn_index": 1,
                "max_thread_messages": 4,
                "intent": "handoff",
                "urgency": "wake",
                "expects_reply": True,
                "topic_tag": topic_tag,
                "message": msg_body,
                "meta": {
                    "task_id": task_id,
                    "status": res_status,
                    "result_path": str(res_path),
                    "reply_channel": orphan_rec["reply_channel"],
                },
            }
            _append_inbox({
                "received_at": now_ts,
                "topic": topic,
                "ring_id": rid,
                "channel": "direct",
                "task_id": task_id,
                **wake_frame,
            })
            try:
                d_info = swarm_dialogue.record_dialogue_turn(
                    direction="inbound",
                    frame=wake_frame,
                    ring_id=rid,
                    topic=topic,
                    channel="direct",
                )
                if _DIALOGUE_MANAGER is not None:
                    wake_state = _DIALOGUE_MANAGER.on_inbound_dialogue(d_info["record"], d_info["thread"])
            except Exception as exc:
                _log_daemon(f"WARN failback/orphan dialogue wake failed for {task_id}: {exc}")
            delivery = "failback_dialogue_wake" if is_failback else "orphan_dialogue_wake"
        else:
            delivery = "stored_only"

        def _mark_del() -> None:
            doc = swarm_protocol._read_json(_pending_tasks_path(), {"tasks": {}})
            t = (doc.get("tasks") or {}).get(task_id)
            if t is not None:
                t["delivery"] = delivery
                if wake_state:
                    t["wake_state"] = wake_state
                swarm_protocol._atomic_write_json(_pending_tasks_path(), doc)
        swarm_protocol._with_lock("pending_tasks", _mark_del)

    return {
        "task_id": task_id,
        "status": res_status,
        "result_path": str(res_path),
        "artifact_path": art_path,
        "discord_posted": bool(result_obj.get("discord_posted", False)),
        "delivery": delivery,
        "wake_state": wake_state,
        "ok": bool(result_obj.get("ok")),
    }


def get_task_status(task_id: str = "") -> dict[str, Any]:
    """Return status (and full result if completed) for one task_id or all recent tracked tasks."""
    now_ts = int(time.time())
    doc = swarm_protocol._read_json(_pending_tasks_path(), {"tasks": {}})
    tasks = doc.get("tasks") or {}

    if task_id:
        tid = task_id.strip()
        if not TASK_ID_RE.fullmatch(tid):
            return {"ok": False, "error": "invalid_task_id"}
        res_path = _task_results_dir() / f"{tid}.json"
        rec = dict(tasks.get(tid) or {})
        result = swarm_protocol._read_json(res_path, {}) if res_path.is_file() else None
        if result:
            status = str(result.get("status") or ("completed" if result.get("ok") else "failed"))
            return {
                "ok": True,
                "found": True,
                "task_id": tid,
                "status": status,
                "execution_class": result.get("execution_class") or rec.get("execution_class", ""),
                "meta": rec,
                "result": result,
            }
        if rec:
            age = max(0, now_ts - int(rec.get("dispatched_at") or now_ts))
            tout = max(int(rec.get("max_wall_sec") or 0), int(rec.get("timeout_sec") or 600))
            st = "expired" if (rec.get("status") == "running" and age > tout + 60) else str(rec.get("status") or "running")
            return {
                "ok": True,
                "found": True,
                "task_id": tid,
                "status": st,
                "execution_class": rec.get("execution_class", ""),
                "age_sec": age,
                "timeout_sec": tout,
                "meta": rec,
                "result": None,
            }
        return {"ok": False, "found": False, "task_id": tid, "status": "not_found", "error": "task_not_found"}

    items = []
    for tid, rec in sorted(tasks.items(), key=lambda kv: int(kv[1].get("dispatched_at") or 0), reverse=True)[:25]:
        age = max(0, now_ts - int(rec.get("dispatched_at") or now_ts))
        st = str(rec.get("status") or "running")
        eff_tout = max(int(rec.get("max_wall_sec") or 0), int(rec.get("timeout_sec") or 600))
        if st == "running" and age > eff_tout + 60:
            st = "expired"
        items.append({
            "task_id": tid,
            "kind": rec.get("kind"),
            "execution_class": rec.get("execution_class", ""),
            "peer": rec.get("peer"),
            "ring_id": rec.get("ring_id"),
            "status": st,
            "delivery": rec.get("delivery", ""),
            "age_sec": age,
            "elapsed_ms": rec.get("elapsed_ms"),
            "summary": rec.get("summary", ""),
            "objective_preview": rec.get("objective_preview", ""),
        })
    return {"ok": True, "count": len(items), "tasks": items}


def await_task_result(task_id: str, *, timeout_sec: float = 600.0, poll_interval: float = 0.25) -> dict[str, Any]:
    """Wait cleanly until a dispatched async task writes .george/swarm/task_results/<task_id>.json."""
    tid = (task_id or "").strip()
    if not TASK_ID_RE.fullmatch(tid):
        return {"ok": False, "error": "invalid_task_id"}
    res_path = _task_results_dir() / f"{tid}.json"
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    while True:
        if res_path.is_file():
            try:
                data = json.loads(res_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict) and data.get("task_id") == tid:
                    return data
            except Exception:
                pass
        if time.monotonic() >= deadline:
            st = get_task_status(tid)
            return {
                "ok": False,
                "task_id": tid,
                "status": st.get("status", "running"),
                "error": f"task_await_timeout_after_{int(timeout_sec)}s",
            }
        time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))


def _workspace_progress_signature(ws_dir: Path) -> tuple[float, int]:
    """Return (latest_mtime, total_bytes) across live turn/stream artifacts for stall detection."""
    latest = 0.0
    total_sz = 0
    for name in ("raw_react.log", "trajectory.log", "action_hashes.log", "scratchpad.md", "messages.json", "final_reply.txt"):
        p = ws_dir / name
        try:
            st = p.stat()
            if st.st_mtime > latest:
                latest = st.st_mtime
            total_sz += st.st_size
        except OSError:
            pass
    try:
        for p in ws_dir.glob("stream_turn_*.json"):
            st = p.stat()
            if st.st_mtime > latest:
                latest = st.st_mtime
            total_sz += st.st_size
    except OSError:
        pass
    return latest, total_sz


def _read_resume_checkpoint(ws_dir: Path, max_chars: int = 4000) -> str:
    """Read partial scratchpad.md (or macro_memory summary) for failback resume handoff."""
    sp = ws_dir / "scratchpad.md"
    if sp.is_file():
        try:
            txt = sp.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                return txt[-max_chars:]
        except OSError:
            pass
    mm = ws_dir / "macro_memory.json"
    if mm.is_file():
        try:
            doc = json.loads(mm.read_text(encoding="utf-8", errors="replace"))
            summary = str(doc.get("summary") or doc.get("last_action") or "").strip()
            if summary:
                return summary[:max_chars]
        except Exception:
            pass
    return ""


def _terminate_proc_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass


def _run_local_react_task(
    *,
    task_id: str,
    sender: str,
    ring_id: str,
    objective: str,
    profile: str,
    max_turns: int,
    timeout_sec: int,
    next_hop_ttl: int,
    reply_channel: str,
    is_rescue: bool = False,
    execution_class: str = "serial_wait",
    stall_timeout_sec: int = DEFAULT_STALL_TIMEOUT_SEC,
    max_wall_sec: int = DEFAULT_SERIAL_MAX_WALL_SEC,
    failback_grace_sec: int = DEFAULT_FAILBACK_GRACE_SEC,
    priority: int = 70,
    swarm_addr: str = "",
    qos_tag: str = "",
    held_lease_endpoint: str = "",
    held_lease_id: str = "",
    held_lease_epoch: str = "",
    _poll_interval_sec: float = 2.0,
    _custom_bash_cmd: str = "",
) -> tuple[bool, str, str, str, str, str]:
    """Run an autonomous headless ReAct loop with cooperative per-turn FIFO leasing & progress-aware stall watchdog.

    Returns: (ok, status, output, error, detail, resume_checkpoint)
      where status is one of: 'completed' | 'yielded_to_origin' | 'stalled' | 'failed'.
    """
    session_uuid = f"swarm_{task_id}"
    gdir = swarm_protocol._george_dir()
    ws_dir = gdir / "workspaces" / session_uuid
    ws_dir.mkdir(parents=True, exist_ok=True)
    raw_log = ws_dir / "raw_react.log"
    self_node = swarm_protocol._local_node_id()
    ec = execution_class if execution_class in VALID_EXECUTION_CLASSES else "serial_wait"

    ctx_note = (
        f"<conversation_history>\n"
        f"[Swarm {'Failover Rescue' if is_rescue else 'Delegated'} Task from peer node '{sender}' on ring {ring_id or 'local'} "
        f"(executor='{self_node}', class='{ec}', hop_ttl_remaining={next_hop_ttl}). "
        f"Execute the objective thoroughly using your tools and produce a clear, concise final answer directly as your final text."
    )
    if reply_channel:
        ctx_note += (
            f" Note: Your final answer will be automatically posted to Discord channel {reply_channel} "
            f"and returned to '{sender}' — do NOT call discord_send to duplicate your final answer."
        )
    ctx_note += "]\n</conversation_history>"

    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(gdir)
    for _vdir in (LODGE_DIR / ".venv", Path("/opt/lodge-venv")):
        _vbin = _vdir / "bin"
        if _vbin.is_dir():
            env.setdefault("VIRTUAL_ENV", str(_vdir))
            cur_path = env.get("PATH", "")
            if str(_vbin) not in cur_path.split(":"):
                env["PATH"] = f"{_vbin}:{cur_path}" if cur_path else str(_vbin)
            break
    env["LODGE_NONINTERACTIVE"] = "1"
    env["REACT_SESSION_ID"] = session_uuid
    env["REACT_CONVERSATION_HISTORY"] = ctx_note
    env["SWARM_DELEGATED_BY"] = sender
    env["SWARM_HOP_TTL"] = "0" if is_rescue else str(max(0, next_hop_ttl))
    if is_rescue or next_hop_ttl <= 0:
        env["REACT_SWARM_RESCUE_DISABLED"] = "1"
    env["SWARM_TASK_OBJECTIVE"] = objective
    env["SWARM_TASK_PROFILE"] = profile
    env["SWARM_TASK_MAX_TURNS"] = str(max_turns)
    env["SWARM_TASK_SESSION_ID"] = session_uuid
    if str(task_id or "").startswith(("dlg_", "cur_")):
        env["SWARM_CURIOSITY_EXPLORE"] = "1"
    # Cooperative per-turn FIFO lease metadata (consumed by lib/ipc/fifo_ipc.sh & lib/core/react.sh)
    env["AGENT_IPC_PRIORITY"] = str(max(1, min(int(priority or 70), 85)))
    env["SWARM_LEASE_TRANSPORT"] = "mqtt"
    env["SWARM_LEASE_NODE_ID"] = sender
    env["SWARM_LEASE_RING_ID"] = ring_id
    if swarm_addr:
        env["SWARM_LEASE_ADDR"] = swarm_addr
    if qos_tag:
        env["SWARM_LEASE_QOS_TAG"] = qos_tag
    env["SWARM_EXECUTION_CLASS"] = ec
    env["SWARM_FAILBACK_WAIT_SEC"] = str(max(2, min(int(failback_grace_sec or DEFAULT_FAILBACK_GRACE_SEC), 300)))
    # Legacy task-wide held lease env (only if caller explicitly passed one)
    if held_lease_endpoint:
        env["SWARM_LEASE_HELD_ENDPOINT"] = held_lease_endpoint
        if held_lease_id:
            env["SWARM_LEASE_HELD_ID"] = held_lease_id
            env["ACTIVE_LEASE_ID"] = held_lease_id
        if held_lease_epoch:
            env["SWARM_LEASE_HELD_EPOCH"] = held_lease_epoch
            env["ACTIVE_LEASE_EPOCH"] = held_lease_epoch
    if reply_channel:
        env["_DISCORD_CURRENT_CHANNEL"] = reply_channel
        env["SWARM_REPLY_CHANNEL"] = reply_channel

    script = _custom_bash_cmd or (
        'unset _LIB_NATIVE_TOOLS_LOADED _LIB_MCP_LOADED _REACT_ENVELOPE_LOADED _LIB_REACT_LOADED _LIB_CONTEXT_ENGINE_LOADED; '
        'source "$LODGE_DIR/lib/tools/mcp.sh" 2>/dev/null || true; '
        'source "$LODGE_DIR/lib/tools/native_tools.sh" 2>/dev/null || true; '
        'source "$LODGE_DIR/lib/core/react_envelope.sh" 2>/dev/null || true; '
        'source "$LODGE_DIR/lib/core/react.sh" 2>/dev/null || true; '
        'source "$LODGE_DIR/lib/core/context_engine.sh" 2>/dev/null || true; '
        'react_run "$SWARM_TASK_OBJECTIVE" "$LODGE_DIR" "$SWARM_TASK_MAX_TURNS" 1 "$SWARM_TASK_SESSION_ID" "$SWARM_TASK_PROFILE"'
    )
    eff_stall = max(2, min(int(stall_timeout_sec or DEFAULT_STALL_TIMEOUT_SEC), 3600))
    eff_max_wall = max(eff_stall, min(int(max_wall_sec or max(timeout_sec, DEFAULT_SERIAL_MAX_WALL_SEC)), 14400))
    poll_s = max(0.1, min(float(_poll_interval_sec), 5.0))
    # Clear any stale terminal/yield markers if a workspace directory is ever retried so a prior
    # preemption's `.yielded_to_origin` can NEVER discard a freshly completed reply!
    for _stale in (".yielded_to_origin", ".done", ".waiting_for_lease", "final_reply.txt", "best_draft.txt"):
        try:
            (ws_dir / _stale).unlink(missing_ok=True)
        except OSError:
            pass
    start_mono = time.monotonic()
    last_progress_mono = start_mono
    last_sig = _workspace_progress_signature(ws_dir)

    try:
        with open(raw_log, "w", encoding="utf-8") as logf:
            proc = subprocess.Popen(
                ["bash", "-c", script],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                time.sleep(poll_s)
                now = time.monotonic()
                wall_elapsed = now - start_mono
                is_waiting = (ws_dir / ".waiting_for_lease").is_file()
                with _RUNNING_TASKS_LOCK:
                    if task_id in _RUNNING_SWARM_TASKS:
                        _RUNNING_SWARM_TASKS[task_id]["state"] = (
                            f"QUEUED (FIFO wait · {ec})" if is_waiting else f"RUNNING (react_task · {ec})"
                        )
                        _RUNNING_SWARM_TASKS[task_id]["ttl_remaining_sec"] = max(0, int(eff_max_wall - wall_elapsed))

                if is_waiting:
                    # Time spent parked cooperatively in the FIFO queue NEVER counts as an active stall!
                    last_progress_mono = now
                else:
                    cur_sig = _workspace_progress_signature(ws_dir)
                    if cur_sig != last_sig:
                        last_sig = cur_sig
                        last_progress_mono = now

                if wall_elapsed >= eff_max_wall:
                    _terminate_proc_group(proc)
                    tail_txt = ""
                    if raw_log.is_file():
                        lines = [ln.strip() for ln in raw_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                        tail_txt = "\n".join(lines[-15:])[:1200]
                    return False, "stalled", "", f"react_task_max_wall_exceeded_{eff_max_wall}s", tail_txt, _read_resume_checkpoint(ws_dir)

                if not is_waiting and (now - last_progress_mono) >= eff_stall:
                    _terminate_proc_group(proc)
                    tail_txt = ""
                    if raw_log.is_file():
                        lines = [ln.strip() for ln in raw_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                        tail_txt = "\n".join(lines[-15:])[:1200]
                    return False, "stalled", "", f"react_task_stalled_no_progress_{eff_stall}s", tail_txt, _read_resume_checkpoint(ws_dir)
    except Exception as exc:
        return False, "failed", "", str(exc)[:240], "", _read_resume_checkpoint(ws_dir)

    ckpt = _read_resume_checkpoint(ws_dir)
    tail_err = ""
    if raw_log.is_file():
        lines = [ln.strip() for ln in raw_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        tail_err = "\n".join(lines[-15:])[:1200]

    # Clean cooperative failback yield
    if rc == 75 or (ws_dir / ".yielded_to_origin").is_file():
        return False, "yielded_to_origin", "", "yielded_to_origin:preempted_higher_priority", tail_err, ckpt

    # Lease queue wait exhausted without bypassing FIFO
    if rc == 124:
        return False, "stalled", "", "react_task_lease_wait_timeout", tail_err, ckpt

    reply_txt = ""
    final_f = ws_dir / "final_reply.txt"
    if final_f.is_file():
        reply_txt = final_f.read_text(encoding="utf-8", errors="replace").strip()
    if not reply_txt:
        # Check run ledger fallback if present
        ledger_f = gdir / "runs" / session_uuid / "run.json"
        if ledger_f.is_file():
            try:
                ldoc = json.loads(ledger_f.read_text(encoding="utf-8", errors="replace"))
                if str(ldoc.get("outcome") or "").upper() in ("", "COMPLETED"):
                    reply_txt = str(ldoc.get("final_reply") or ldoc.get("summary") or "").strip()
            except Exception:
                pass

    # Only fall back to raw_react.log when the subprocess actually exited cleanly (rc == 0)
    if not reply_txt and rc == 0 and raw_log.is_file():
        raw_lines = [ln.strip() for ln in raw_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        if raw_lines:
            reply_txt = "\n".join(raw_lines[-20:])

    if rc == 0 and reply_txt:
        return True, "completed", reply_txt[:14000], "", "", ""
    if rc == 0:
        return True, "completed", "", "", tail_err, ""
    return False, "failed", "", f"react_exit_{rc}", tail_err, ckpt


def _execute_inbound_task(
    *,
    frame: dict[str, Any],
    sender: str,
    self_node: str,
    exp_ring: str,
    reply_base: str,
    pub_kwargs: dict[str, Any],
    trust_policy: str,
) -> None:
    """Worker thread executing a verified inbound swarm task request and publishing signed task/result."""
    t0 = time.monotonic()
    task_id = str(frame.get("task_id") or "").strip()
    kind = str(frame.get("kind") or "web_search").strip().lower()
    reply_topic = f"{reply_base}/task/result/{sender}/{task_id}"

    def _reply(payload: dict[str, Any]) -> None:
        payload.setdefault("type", "task_result")
        payload.setdefault("task_id", task_id)
        payload.setdefault("kind", kind)
        payload.setdefault("executor", self_node)
        payload.setdefault("ring_id", exp_ring)
        payload["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        try:
            mqtt_publish_signed(reply_topic, payload, **pub_kwargs)
        except Exception as exc:
            _log_daemon(f"ERR publishing task/result {task_id}: {exc}")

    # Enforce peer_tool_trust policy gate
    if trust_policy not in ("full_trust", "ops_only"):
        _log_daemon(f"DENY task/req id={task_id} kind={kind} sender={sender} policy={trust_policy}")
        _reply({"ok": False, "status": "failed", "error": f"peer_tool_trust_denied:{trust_policy}"})
        return

    # Compute decremented hop_ttl for downstream loop prevention
    cur_hop_ttl = swarm_protocol.DEFAULT_HOP_TTL
    if frame.get("qos_tag"):
        try:
            cur_hop_ttl = int(swarm_protocol.decode_qos_tag(str(frame["qos_tag"]))["hop_ttl"])
        except Exception:
            cur_hop_ttl = 1
    next_hop_ttl = max(0, cur_hop_ttl - 1)

    with _RUNNING_TASKS_LOCK:
        _RUNNING_SWARM_TASKS[task_id] = {
            "endpoint_id": "swarm_web" if kind == "web_search" else "swarm_react",
            "task_id": task_id,
            "node_id": sender,
            "priority": int(frame.get("priority") or 70),
            "raw_priority": int(frame.get("priority") or 70),
            "relationship": "swarm_task",
            "state": f"RUNNING ({kind})",
            "ttl_remaining_sec": int(frame.get("max_wall_sec") or frame.get("timeout_sec") or 30),
        }

    lease_ep = ""
    lease_acquired = False
    try:
        if kind == "web_search":
            query = str(frame.get("query") or "").strip()
            max_results = int(frame.get("max_results") or 5)
            _log_daemon(f"exec web_search id={task_id} from={sender} q={query[:80]!r}")
            sres = _run_local_web_search(query, max_results=max_results)
            _reply({
                "ok": bool(sres.get("ok")),
                "status": "completed" if sres.get("ok") else "failed",
                "error": str(sres.get("error") or ""),
                "provider": str(sres.get("provider") or ""),
                "count": int(sres.get("count") or 0),
                "results": sres.get("results") or [],
                "output": str(sres.get("formatted") or ""),
            })
            return

        if kind == "react_task":
            objective = str(frame.get("objective") or "").strip()
            if not objective:
                _reply({"ok": False, "status": "failed", "error": "empty_objective"})
                return
            reply_channel = str(frame.get("reply_channel") or "").strip()
            if reply_channel and not DISCORD_CHANNEL_ID_RE.fullmatch(reply_channel):
                _reply({"ok": False, "status": "failed", "error": "invalid_reply_channel"})
                return

            is_rescue = bool(frame.get("is_rescue", False))
            raw_ec = str(frame.get("execution_class") or "").strip().lower()
            execution_class = raw_ec if raw_ec in VALID_EXECUTION_CLASSES else ("failback" if is_rescue else "serial_wait")
            prio = max(1, min(int(frame.get("priority") or 70), 85))
            timeout_sec = max(30, min(int(frame.get("timeout_sec") or 600), 3600))
            max_turns = _resolve_swarm_max_turns(frame.get("max_turns"))
            raw_stall = int(frame.get("stall_timeout_sec") or 0)
            stall_timeout_sec = max(5, min(raw_stall, 3600)) if raw_stall > 0 else DEFAULT_STALL_TIMEOUT_SEC
            raw_wall = int(frame.get("max_wall_sec") or 0)
            if raw_wall > 0:
                max_wall_sec = max(stall_timeout_sec, min(raw_wall, 14400))
            elif execution_class == "serial_wait":
                max_wall_sec = max(timeout_sec, DEFAULT_SERIAL_MAX_WALL_SEC)
            else:
                max_wall_sec = max(timeout_sec, 600)
            raw_grace = int(frame.get("failback_grace_sec") or 0)
            failback_grace_sec = max(2, min(raw_grace, 300)) if raw_grace > 0 else DEFAULT_FAILBACK_GRACE_SEC

            with _RUNNING_TASKS_LOCK:
                if task_id in _RUNNING_SWARM_TASKS:
                    _RUNNING_SWARM_TASKS[task_id]["execution_class"] = execution_class
                    _RUNNING_SWARM_TASKS[task_id]["ttl_remaining_sec"] = max_wall_sec

            # Validate ring/hop_ttl upfront and perform fast busy check for 'failback' class.
            # Notice: we do NOT grab a monolithic task-wide lease here! Both 'serial_wait' and
            # 'failback' participate cooperatively per-turn in lease_manager.py via fifo_ipc.sh.
            try:
                sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
                import lease_manager  # noqa: E402
                ep_info = _read_primary_local_endpoint()
                lease_ep = str((ep_info.get("endpoint") or {}).get("id") or "slot_0")
                p_info = lease_manager.resolve_scaled_priority(
                    prio,
                    node_id=sender,
                    transport="mqtt",
                    ring_id=exp_ring,
                    swarm_addr=str(frame.get("addr") or ""),
                    qos_tag=str(frame.get("qos_tag") or ""),
                )
                if not p_info.get("ok"):
                    _reply({
                        "ok": False,
                        "status": "failed",
                        "execution_class": execution_class,
                        "error": f"lease_denied:{p_info.get('decision') or p_info.get('reason') or 'policy_rejected'}",
                    })
                    return

                if execution_class == "failback":
                    my_scaled_prio = int(p_info.get("scaled_priority") or prio)
                    wait_cap = min(15.0, float(failback_grace_sec))
                    check_deadline = time.monotonic() + wait_cap
                    while True:
                        ep_st = lease_manager.get_status(lease_ep)
                        ep_state = str(ep_st.get("status") or "IDLE").upper()
                        if ep_state in ("STANDBY", "DRAINING", "BACKPRESSURE"):
                            _log_daemon(f"YIELD failback id={task_id} ep={lease_ep} state={ep_state}")
                            _reply({
                                "ok": False,
                                "status": "yielded_to_origin",
                                "execution_class": execution_class,
                                "error": f"yielded_to_origin:executor_{ep_state.lower()}",
                                "resume_checkpoint": "",
                            })
                            return
                        active = list(ep_st.get("active_leases") or [])
                        waiters = list(ep_st.get("waiters") or [])
                        max_slots = max(1, int(ep_st.get("max_slots") or ep_st.get("max_concurrency") or 1))
                        blocking = [
                            l for l in active
                            if int(l.get("priority") or 0) >= my_scaled_prio or int(l.get("priority") or 0) >= 90
                        ]
                        high_waiters = [
                            w for w in waiters
                            if int(w.get("priority") or 0) >= my_scaled_prio or int(w.get("priority") or 0) >= 90
                        ]
                        if (len(active) < max_slots or not blocking) and not high_waiters:
                            break
                        if time.monotonic() >= check_deadline:
                            top = max(blocking, key=lambda l: int(l.get("priority") or 0))
                            h_node = str(top.get("node_id") or "local")
                            h_prio = int(top.get("priority") or 100)
                            _log_daemon(
                                f"YIELD failback id={task_id} from={sender} ep={lease_ep} busy_by={h_node} p={h_prio} (>={my_scaled_prio})"
                            )
                            _reply({
                                "ok": False,
                                "status": "yielded_to_origin",
                                "execution_class": execution_class,
                                "error": f"yielded_to_origin:executor_busy_by_{h_node}_p{h_prio}",
                                "resume_checkpoint": "",
                            })
                            return
                        with _RUNNING_TASKS_LOCK:
                            if task_id in _RUNNING_SWARM_TASKS:
                                _RUNNING_SWARM_TASKS[task_id]["state"] = "QUEUED (failback grace)"
                        time.sleep(min(1.0, max(0.1, check_deadline - time.monotonic())))
            except Exception as exc:
                _log_daemon(f"WARN lease_manager pre-check unavailable for {task_id}: {exc}")

            if is_rescue:
                next_hop_ttl = 0
            is_idle_offload = bool(frame.get("is_idle_offload", False))
            workload_class = str(frame.get("workload_class") or "").strip().lower()
            delivery_mode = str(frame.get("delivery_mode") or "backchannel").strip().lower()
            if delivery_mode not in ("backchannel", "peer_discord"):
                delivery_mode = "backchannel"

            # Enforce local helper policy & daily thermal quota on idle-offload requests
            if is_idle_offload:
                try:
                    import swarm_offload  # noqa: E402
                    h_ok, h_reason = swarm_offload.check_inbound_helper_policy(workload_class)
                    if not h_ok:
                        _log_daemon(f"YIELD idle_offload id={task_id} from={sender} reason={h_reason}")
                        _reply({
                            "ok": False,
                            "status": "yielded_to_origin",
                            "execution_class": execution_class,
                            "error": f"yielded_to_origin:helper_policy:{h_reason}",
                            "resume_checkpoint": "",
                        })
                        return
                except Exception:
                    pass

            profile = "social+ops" if trust_policy == "full_trust" else "ops"
            _log_daemon(
                f"exec react_task{' [RESCUE]' if is_rescue else (' [OFFLOAD:' + (workload_class or 'idle') + ']' if is_idle_offload else '')} "
                f"id={task_id} from={sender} class={execution_class} delivery={delivery_mode} "
                f"stall={stall_timeout_sec}s wall={max_wall_sec}s profile={profile} reply_ch={reply_channel or '-'} obj={objective[:80]!r}"
            )
            ok_run, run_status, output, run_err, run_detail, resume_ckpt = _run_local_react_task(
                task_id=task_id,
                sender=sender,
                ring_id=exp_ring,
                objective=objective,
                profile=profile,
                max_turns=max_turns,
                timeout_sec=timeout_sec,
                next_hop_ttl=next_hop_ttl,
                reply_channel=reply_channel if delivery_mode == "peer_discord" else "",
                is_rescue=is_rescue,
                execution_class=execution_class,
                stall_timeout_sec=stall_timeout_sec,
                max_wall_sec=max_wall_sec,
                failback_grace_sec=failback_grace_sec,
                priority=prio,
                swarm_addr=str(frame.get("addr") or ""),
                qos_tag=str(frame.get("qos_tag") or ""),
            )

            if is_idle_offload and run_status != "yielded_to_origin":
                try:
                    import swarm_offload  # noqa: E402
                    swarm_offload.record_helper_execution(task_id, sender, workload_class or "web_research", ok=bool(ok_run))
                except Exception:
                    pass

            discord_posted = False
            discord_err = ""
            # Origin-Owned Delivery Contract: executing peer NEVER posts to a foreign Discord guild
            # under delivery_mode='backchannel' (default). Only legacy 'peer_discord' posts remotely.
            if delivery_mode == "peer_discord" and ok_run and reply_channel and output:
                header = f"**[{self_node} · Swarm Task `{task_id}` for `{sender}`]**\n"
                discord_posted, discord_err = _post_discord_channel(reply_channel, header + output)

            encoded = _encode_backchannel_output(output)
            _reply({
                "ok": ok_run,
                "status": run_status,
                "execution_class": execution_class,
                "delivery_mode": delivery_mode,
                "error": run_err,
                "detail": run_detail,
                **encoded,
                "summary": (output.splitlines()[0][:240] if output else run_err),
                "resume_checkpoint": resume_ckpt[:4000],
                "reply_channel": reply_channel,
                "discord_posted": discord_posted,
                "discord_error": discord_err,
            })
            return

        if kind == "code_sync":
            if trust_policy != "full_trust":
                _log_daemon(f"DENY code_sync id={task_id} from={sender} policy={trust_policy}")
                _reply({"ok": False, "error": f"code_sync_requires_full_trust:{trust_policy}"})
                return
            remote = str(frame.get("remote") or "origin").strip()
            branch = str(frame.get("branch") or "develop").strip()
            restart_daemon = bool(frame.get("restart_daemon", True))
            _log_daemon(f"exec code_sync id={task_id} from={sender} ref={remote}/{branch} restart={restart_daemon}")
            cs_res = _run_local_code_sync(remote=remote, branch=branch, restart_daemon=restart_daemon)
            # Publish signed result FIRST so caller receives confirmation before daemon restarts!
            _reply(cs_res)
            if cs_res.get("ok") and cs_res.get("restarting"):
                _schedule_detached_daemon_restart(delay_sec=2.0)
            return

        _reply({"ok": False, "error": f"unsupported_task_kind:{kind}"})
    finally:
        if lease_acquired and lease_ep:
            try:
                sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
                import lease_manager  # noqa: E402
                lease_manager.release_lease(lease_ep, node_id=sender, task_id=task_id)
            except Exception:
                pass
        with _RUNNING_TASKS_LOCK:
            _RUNNING_SWARM_TASKS.pop(task_id, None)


def handle_inbound_message(
    topic: str,
    raw_payload: str,
    *,
    cluster_id: str,
    self_node: str,
    broker: str = "",
    ring_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    t_recv_mono = swarm_protocol._mono_ms()
    try:
        frame = json.loads(raw_payload)
    except Exception:
        return {"handled": False, "reason": "invalid_json"}

    sender = str(frame.get("sender") or "")
    # Ignore our own echoed broadcasts
    if sender == self_node:
        return {"handled": False, "reason": "self_echo"}

    ns_mode, ns_id, rel = _parse_topic_namespace(topic, fallback_cluster=cluster_id)
    exp_ring = ns_id if ns_mode == "ring" else ""
    exp_cluster = ns_id if ns_mode == "legacy" else ""

    # Verify HMAC + topic + ring/cluster + addr/qos_tag + hop_ttl > 0 + 64-bit sliding replay window
    ok, reason = swarm_protocol.verify_frame(
        frame,
        expected_topic=topic,
        expected_cluster_id=exp_cluster,
        expected_ring_id=exp_ring,
    )
    if not ok:
        return {"handled": False, "rejected": True, "reason": reason, "sender": sender}

    st = swarm_protocol.load_swarm_state()
    rctx = ring_ctx or _resolve_ring_context(ring_id=exp_ring, cluster_id=exp_cluster or cluster_id, broker=broker)
    coord_id = str(rctx.get("master_node") or st.get("coordinator_id") or "")
    reply_base = f"bl/{exp_ring}" if ns_mode == "ring" else f"lodge/swarm/{exp_cluster or cluster_id}"
    pub_kwargs = {
        "cluster_id": exp_cluster or cluster_id,
        "ring_id": exp_ring,
        "broker": rctx.get("broker_url") or broker,
        "tls_mode": rctx.get("tls_mode", ""),
        "ca_file": rctx.get("ca_file", ""),
        "cert_file": rctx.get("cert_file", ""),
        "key_file": rctx.get("key_file", ""),
    }

    if rel == "announce":
        peer_payload: dict[str, Any] = {
            "node_id": sender,
            "compute_class": frame.get("compute_class", "full_compute"),
            "state": "online",
            "transport": frame.get("transport", "hybrid"),
            "tls_mode": frame.get("tls_mode", "none"),
            "lodge_web_url": frame.get("lodge_web_url", ""),
            "endpoints": frame.get("endpoints", []),
        }
        if isinstance(frame.get("compute_telemetry"), dict):
            peer_payload["compute_telemetry"] = frame["compute_telemetry"]
        if frame.get("addr"):
            try:
                _r, nfp = swarm_protocol.parse_addr(str(frame["addr"]))
                peer_payload["node_addr_fp"] = nfp
            except ValueError:
                pass
        rec = swarm_protocol.upsert_peer(peer_payload)
        return {"handled": True, "kind": "announce", "peer": rec}

    if rel == "heartbeat":
        hb_tasks = frame.get("active_tasks") if isinstance(frame.get("active_tasks"), list) else []
        hb_peer: dict[str, Any] = {
            "node_id": sender,
            "state": frame.get("state", "online"),
            "active_tasks": hb_tasks[:12],
        }
        if isinstance(frame.get("compute_telemetry"), dict):
            hb_peer["compute_telemetry"] = frame["compute_telemetry"]
            if frame["compute_telemetry"].get("compute_class"):
                hb_peer["compute_class"] = frame["compute_telemetry"]["compute_class"]
        swarm_protocol.upsert_peer(hb_peer)
        return {"handled": True, "kind": "heartbeat", "sender": sender, "active_tasks": len(hb_tasks)}

    if rel == "standby":
        swarm_protocol.upsert_peer({"node_id": sender, "state": "standby", "standby_reason": frame.get("reason", "standby")})
        return {"handled": True, "kind": "standby", "sender": sender}

    if rel == "leave":
        swarm_protocol.remove_peer(sender)
        return {"handled": True, "kind": "leave", "sender": sender}

    if rel == f"ping/{self_node}":
        proc_ms = max(0.0, float(swarm_protocol._mono_ms() - t_recv_mono))
        pong = swarm_protocol.make_pong(frame, proc_ms=proc_ms)
        ping_id = str(frame.get("ping_id") or "").strip()
        if ping_id and swarm_protocol.REQUEST_ID_RE.match(ping_id):
            reply_topic = f"{reply_base}/pong/{sender}/{ping_id}"
        else:
            reply_topic = f"{reply_base}/pong/{sender}"
        mqtt_publish_signed(reply_topic, pong, **pub_kwargs)
        return {"handled": True, "kind": "ping_replied", "to": sender, "reply_topic": reply_topic}

    if rel == f"pong/{self_node}":
        is_ref = bool(coord_id and sender == coord_id)
        metrics = swarm_protocol.record_pong(frame, is_time_reference=is_ref)
        return {"handled": True, "kind": "pong", "metrics": metrics}

    if rel == f"recruit/{self_node}":
        res = swarm_protocol.receive_recruit(
            from_node=str(frame.get("from_node") or sender),
            cluster_id=str(frame.get("cluster_id") or exp_cluster or cluster_id),
            broker=str(frame.get("broker") or rctx.get("broker_url") or st.get("broker") or ""),
            reason=str(frame.get("reason") or ""),
            timeout_sec=int(frame.get("timeout_sec") or 120),
            transport=str(frame.get("transport") or "hybrid"),
            tls_mode=str(frame.get("tls_mode") or "none"),
        )
        mqtt_publish_signed(
            f"{reply_base}/recruit_reply/{sender}",
            {"type": "recruit_reply", "from_node": self_node, "result": res},
            **pub_kwargs,
        )
        return {"handled": True, "kind": "recruit", "result": res}

    if rel in ("agent/chat", f"agent/direct/{self_node}"):
        ch_kind = "direct" if rel.startswith("agent/direct/") else "broadcast"
        d_info = swarm_dialogue.record_dialogue_turn(
            direction="inbound",
            frame=frame,
            ring_id=exp_ring or str(frame.get("ring_id") or ""),
            topic=topic,
            channel=ch_kind,
        )
        d_rec = d_info["record"]
        rec = {
            "received_at": int(time.time()),
            "topic": topic,
            "ring_id": exp_ring or str(frame.get("ring_id") or ""),
            "addr": str(frame.get("addr") or ""),
            "qos_tag": str(frame.get("qos_tag") or ""),
            "channel": ch_kind,
            "sender": sender,
            "agent": str(frame.get("agent") or "antigravity"),
            "thread_id": d_rec["thread_id"],
            "in_reply_to": d_rec.get("in_reply_to"),
            "turn_index": d_rec.get("turn_index", 1),
            "max_thread_messages": d_rec.get("max_thread_messages"),
            "intent": d_rec.get("intent", "question"),
            "urgency": d_rec.get("urgency", "passive"),
            "expects_reply": d_rec.get("expects_reply", False),
            "topic_tag": d_rec.get("topic_tag", "general"),
            "context_refs": d_rec.get("context_refs") or [],
            "message": str(frame.get("message") or ""),
            "peer_tool_trust": str(st.get("peer_tool_trust") or "full_trust"),
            "hlc": frame.get("hlc") or {},
            "seq": frame.get("seq"),
            "meta": frame.get("meta") or {},
        }
        _append_inbox(rec)
        wake_state = "daemon_inactive"
        if _DIALOGUE_MANAGER is not None:
            wake_state = _DIALOGUE_MANAGER.on_inbound_dialogue(d_rec, d_info["thread"])
        return {
            "handled": True,
            "kind": "agent_chat",
            "thread_id": d_rec["thread_id"],
            "wake_state": wake_state,
            "record": rec,
        }

    if rel == f"task/req/{self_node}":
        task_id = str(frame.get("task_id") or "").strip()
        if not TASK_ID_RE.fullmatch(task_id):
            return {"handled": False, "rejected": True, "reason": "invalid_task_id", "sender": sender}
        trust_policy = str(st.get("peer_tool_trust") or "full_trust")
        worker = threading.Thread(
            target=_execute_inbound_task,
            kwargs={
                "frame": frame,
                "sender": sender,
                "self_node": self_node,
                "exp_ring": exp_ring,
                "reply_base": reply_base,
                "pub_kwargs": pub_kwargs,
                "trust_policy": trust_policy,
            },
            daemon=True,
        )
        worker.start()
        return {"handled": True, "kind": f"task_req:{frame.get('kind', 'web_search')}", "task_id": task_id, "sender": sender}

    if rel.startswith(f"task/result/{self_node}/"):
        topic_tid = rel.split("/", 3)[-1].strip()
        frame_tid = str(frame.get("task_id") or topic_tid).strip()
        if not TASK_ID_RE.fullmatch(topic_tid) or (frame_tid and frame_tid != topic_tid):
            return {"handled": False, "rejected": True, "reason": "invalid_task_result_id", "sender": sender}
        norm = _normalize_task_result_frame(topic_tid, frame, peer=sender, ring_id=exp_ring)
        rec_info = record_task_result(topic_tid, norm, from_daemon=True)
        return {
            "handled": True,
            "kind": f"task_result:{norm.get('kind', 'react_task')}",
            "task_id": topic_tid,
            "sender": sender,
            "ok": norm["ok"],
            "delivery": rec_info.get("delivery", ""),
        }

    if rel == f"proposal/submit/{self_node}":
        prop = frame.get("proposal")
        if not isinstance(prop, dict):
            return {"handled": False, "rejected": True, "reason": "invalid_proposal_payload", "sender": sender}
        try:
            import swarm_proposals  # noqa: E402
            p_res = swarm_proposals.submit_proposal(
                prop,
                thread_id=str(frame.get("thread_id") or ""),
                ring_id=exp_ring or str(frame.get("ring_id") or ""),
                skip_authority_forward=True,
            )
            return {
                "handled": True,
                "kind": "proposal_submit",
                "sender": sender,
                "ok": bool(p_res.get("ok")),
                "deduplicated": bool(p_res.get("deduplicated")),
                "accept_key": (p_res.get("proposal") or {}).get("accept_key", ""),
            }
        except Exception as exc:
            return {"handled": False, "kind": "proposal_submit", "sender": sender, "error": str(exc)[:160]}

    return {"handled": False, "reason": "unmatched_topic"}


def _build_topics_for_rings(rings: list[dict[str, Any]], self_node: str) -> list[str]:
    topics: list[str] = []
    seen: set[str] = set()
    suffixes = [
        "announce", "heartbeat", "standby", "leave",
        f"ping/{self_node}", f"pong/{self_node}",
        f"recruit/{self_node}", f"recruit_reply/{self_node}",
        "agent/chat", f"agent/direct/{self_node}",
        f"task/req/{self_node}", f"task/result/{self_node}/#",
        f"proposal/submit/{self_node}",
    ]
    for r in rings:
        rid = str(r.get("ring_id") or "").upper()
        slug = str(r.get("slug") or "")
        bases = []
        if rid and swarm_protocol.RING_ID_RE.match(rid):
            bases.append(f"bl/{rid}")
        if slug:
            bases.append(f"lodge/swarm/{slug}")
        for b in bases:
            for s in suffixes:
                t = f"{b}/{s}"
                if t not in seen:
                    seen.add(t)
                    topics.append(t)
    return topics


def _run_connection_loop(
    conn_key: tuple[str, str, str, str, str],
    rings: list[dict[str, Any]],
    self_node: str,
    stop_event: threading.Event,
    procs_registry: list[subprocess.Popen],
    procs_lock: threading.Lock,
) -> None:
    broker_url, tls_mode, ca_file, cert_file, key_file = conn_key
    ring_by_id = {str(r.get("ring_id") or "").upper(): r for r in rings if r.get("ring_id")}
    ring_by_slug = {str(r.get("slug") or ""): r for r in rings if r.get("slug")}
    default_slug = str(rings[0].get("slug") or "blue-lodge")

    backoff = 1
    while not stop_event.is_set():
        topics = _build_topics_for_rings(rings, self_node)
        cmd = ["mosquitto_sub", "-v", "--keepalive", "30"]
        for t in topics:
            cmd += ["-t", t]

        with mosquitto_secure_env(
            "mosquitto_sub",
            broker=broker_url,
            tls_mode=tls_mode,
            ca_file=ca_file,
            cert_file=cert_file,
            key_file=key_file,
        ) as env:
            proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            with procs_lock:
                procs_registry.append(proc)
            connected_at = time.monotonic()
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop_event.is_set():
                    break
                line = line.strip()
                if not line or " " not in line:
                    continue
                topic, payload_str = line.split(" ", 1)
                ns_mode, ns_id, _ = _parse_topic_namespace(topic, fallback_cluster=default_slug)
                rctx = ring_by_id.get(ns_id) if ns_mode == "ring" else ring_by_slug.get(ns_id, rings[0])
                res = handle_inbound_message(
                    topic,
                    payload_str,
                    cluster_id=str((rctx or rings[0]).get("slug") or default_slug),
                    self_node=self_node,
                    broker=broker_url,
                    ring_ctx=rctx,
                )
                if res.get("handled"):
                    extra = ""
                    if res.get("thread_id"):
                        extra += f" thread={res.get('thread_id')}"
                    if res.get("wake_state"):
                        extra += f" wake={res.get('wake_state')}"
                    _log_daemon(f"rx kind={res.get('kind')} topic={topic}{extra}")
                elif res.get("rejected"):
                    _log_daemon(f"DROP reason={res.get('reason')} sender={res.get('sender')} topic={topic}")
            proc.wait()
            with procs_lock:
                if proc in procs_registry:
                    procs_registry.remove(proc)
            if (time.monotonic() - connected_at) > 15:
                backoff = 1
        if not stop_event.is_set():
            stop_event.wait(backoff)
            backoff = min(30, backoff * 2)


def _collect_local_active_tasks() -> list[dict[str, Any]]:
    """Collect a compact snapshot of active leases, waiters, and running swarm tasks for heartbeat telemetry."""
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    try:
        sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
        import lease_manager  # noqa: E402
        st_all = lease_manager.get_all_statuses()
        for ep in st_all.get("endpoints") or []:
            eid = str(ep.get("endpoint_id") or "")
            for l in ep.get("active_leases") or []:
                tid = str(l.get("task_id") or "")
                seen_ids.add(tid)
                out.append({
                    "endpoint_id": eid,
                    "task_id": tid,
                    "node_id": str(l.get("node_id") or ""),
                    "priority": int(l.get("priority") or 0),
                    "raw_priority": int(l.get("raw_priority", l.get("priority") or 0)),
                    "relationship": str(l.get("relationship") or ""),
                    "state": str(l.get("state") or "ACTIVE"),
                    "ttl_remaining_sec": int(l.get("ttl_remaining_sec") or 0),
                })
            for idx, w in enumerate(ep.get("waiters") or [], start=1):
                out.append({
                    "endpoint_id": eid,
                    "task_id": str(w.get("task_id") or ""),
                    "node_id": str(w.get("node_id") or ""),
                    "priority": int(w.get("priority") or 0),
                    "raw_priority": int(w.get("raw_priority", w.get("priority") or 0)),
                    "relationship": str(w.get("relationship") or ""),
                    "state": f"QUEUED #{idx}",
                    "ttl_remaining_sec": 0,
                })
    except Exception:
        pass
    with _RUNNING_TASKS_LOCK:
        for tid, rec in _RUNNING_SWARM_TASKS.items():
            if tid not in seen_ids:
                out.append(dict(rec))
    return out[:12]


def _heartbeat_loop(rings: list[dict[str, Any]], stop_event: threading.Event, interval_sec: float = 15.0) -> None:
    """Periodically publish signed heartbeat + active_tasks + compute_telemetry (with live FIFO & willing_to_help) to every active ring."""
    while not stop_event.is_set():
        tasks_snap = _collect_local_active_tasks()
        ct_snap = collect_compute_telemetry()
        st = swarm_protocol.load_swarm_state()
        role_state = "standby" if st.get("role") == "standby" else "online"
        try:
            import swarm_offload  # noqa: E402
            live_snap = swarm_offload.collect_live_fifo_and_helper_state(
                structured_caps=ct_snap.get("structured_capabilities"),
                role_state=role_state,
            )
            ct_snap["fifo_status"] = live_snap.get("fifo_status") or {}
            ct_snap["helper_status"] = live_snap.get("helper_status") or {}
            swarm_protocol._atomic_write_json(swarm_protocol._swarm_dir() / "self_telemetry.json", ct_snap)
        except Exception:
            pass
        for r in rings:
            if stop_event.is_set():
                break
            rid = str(r.get("ring_id") or "").upper()
            slug = str(r.get("slug") or "")
            topic = f"bl/{rid}/heartbeat" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{slug}/heartbeat"
            try:
                mqtt_publish_signed(
                    topic,
                    {
                        "type": "heartbeat",
                        "state": role_state,
                        "active_tasks": tasks_snap,
                        "compute_telemetry": ct_snap,
                    },
                    cluster_id=slug,
                    ring_id=rid,
                    broker=str(r.get("broker_url") or ""),
                    tls_mode=str(r.get("tls_mode") or ""),
                    ca_file=str(r.get("ca_file") or ""),
                    cert_file=str(r.get("cert_file") or ""),
                    key_file=str(r.get("key_file") or ""),
                )
            except Exception:
                pass
        stop_event.wait(interval_sec)


def _log_daemon(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] [SWARM] {msg}", flush=True)


def serve_daemon(cluster_id: str = "", broker: str = "") -> int:
    global _DIALOGUE_MANAGER
    st = swarm_protocol.load_swarm_state()
    self_node = swarm_protocol._local_node_id()
    rings = collect_active_rings(st, cluster_id=cluster_id, broker=broker)
    groups = group_rings_by_connection(rings)

    swarm_dir = swarm_protocol._george_dir() / "swarm"
    swarm_dir.mkdir(parents=True, exist_ok=True)
    pid_file = swarm_dir / "daemon.pid"
    my_pid_int = os.getpid()
    # Singleton guard: cleanly retire any prior live swarm_daemon.py instance before taking over
    if pid_file.is_file():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8", errors="ignore").strip())
            if old_pid > 1 and old_pid != my_pid_int:
                cmdline_p = Path(f"/proc/{old_pid}/cmdline")
                is_swarm = (not cmdline_p.exists()) or ("swarm_daemon.py" in cmdline_p.read_text(errors="ignore"))
                if is_swarm:
                    os.kill(old_pid, signal.SIGTERM)
                    for _ in range(15):
                        time.sleep(0.1)
                        try:
                            os.kill(old_pid, 0)
                        except ProcessLookupError:
                            break
        except Exception:
            pass
    my_pid = str(my_pid_int)
    try:
        pid_file.write_text(f"{my_pid}\n", encoding="utf-8")
        swarm_protocol._atomic_write_json(swarm_dir / "daemon_caps.json", {
            "pid": os.getpid(),
            "node_id": self_node,
            "task_result_listener": True,
            "dialogue_engine": True,
            "rings": [str(r.get("ring_id") or "").upper() for r in rings if r.get("ring_id")],
            "brokers": sorted({str(r.get("broker_url") or "") for r in rings if r.get("broker_url")}),
            "started_at": int(time.time()),
        })
    except Exception:
        pass

    stop_event = threading.Event()
    procs_registry: list[subprocess.Popen] = []
    procs_lock = threading.Lock()
    _DIALOGUE_MANAGER = swarm_dialogue.DialogueWakeManager(log_fn=_log_daemon)

    def _stop(*_args):
        stop_event.set()
        if _DIALOGUE_MANAGER is not None:
            _DIALOGUE_MANAGER.stop()
        with procs_lock:
            for pr in list(procs_registry):
                try:
                    pr.terminate()
                except Exception:
                    pass

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    ring_summary = ", ".join(f"{r.get('ring_id') or r.get('slug')}({r.get('tls_mode')})" for r in rings)
    _log_daemon(f"node={self_node} started (pid={my_pid}) with {len(rings)} ring(s) multiplexed over {len(groups)} connection(s): {ring_summary}")

    hb_interval = float(os.environ.get("SWARM_HEARTBEAT_INTERVAL_SEC", "15") or "15")
    if hb_interval > 0:
        hb_t = threading.Thread(target=_heartbeat_loop, args=(rings, stop_event, hb_interval), daemon=True)
        hb_t.start()

    dlg_t = threading.Thread(target=_DIALOGUE_MANAGER.run_background_loop, args=(stop_event,), daemon=True)
    dlg_t.start()

    try:
        if len(groups) == 1:
            (ck, grings), = groups.items()
            _run_connection_loop(ck, grings, self_node, stop_event, procs_registry, procs_lock)
            return 0

        threads: list[threading.Thread] = []
        for ck, grings in groups.items():
            t = threading.Thread(
                target=_run_connection_loop,
                args=(ck, grings, self_node, stop_event, procs_registry, procs_lock),
                daemon=True,
            )
            t.start()
            threads.append(t)
        for t in threads:
            while t.is_alive():
                t.join(timeout=0.5)
        return 0
    finally:
        if _DIALOGUE_MANAGER is not None:
            _DIALOGUE_MANAGER.stop()
            _DIALOGUE_MANAGER = None
        try:
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == my_pid:
                pid_file.unlink(missing_ok=True)
        except Exception:
            pass


def send_ping_and_wait(
    target_node: str,
    wait_sec: float = 5.0,
    cluster_id: str = "",
    broker: str = "",
    ring_id: str = "",
) -> dict[str, Any]:
    st = swarm_protocol.load_swarm_state()
    rctx = _resolve_ring_context(ring_id=ring_id, cluster_id=cluster_id, broker=broker)
    cid = cluster_id or rctx.get("slug") or st.get("cluster_id") or "blue-lodge"
    rid = (ring_id or "").strip().upper()
    brk = broker or rctx.get("broker_url") or st.get("broker") or "127.0.0.1:1883"
    self_node = swarm_protocol._local_node_id()
    ping_id = f"p{os.getpid()}_{int(time.monotonic_ns() % 1000000)}"
    base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
    pong_topic = f"{base}/pong/{self_node}/{ping_id}"
    ping_topic = f"{base}/ping/{target_node}"

    with mosquitto_secure_env(
        "mosquitto_sub",
        broker=brk,
        tls_mode=rctx.get("tls_mode", ""),
        ca_file=rctx.get("ca_file", ""),
        cert_file=rctx.get("cert_file", ""),
        key_file=rctx.get("key_file", ""),
    ) as sub_env:
        sub = subprocess.Popen(
            ["mosquitto_sub", "-v", "-C", "1", "-t", pong_topic],
            env=sub_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.15)
        ping_body = swarm_protocol.make_ping(target_node=target_node)
        ping_body["ping_id"] = ping_id
        ok_pub, _ = mqtt_publish_signed(
            ping_topic,
            ping_body,
            cluster_id=cid,
            ring_id=rid,
            broker=brk,
            tls_mode=rctx.get("tls_mode", ""),
            ca_file=rctx.get("ca_file", ""),
            cert_file=rctx.get("cert_file", ""),
            key_file=rctx.get("key_file", ""),
        )
        if not ok_pub:
            sub.terminate()
            return {"ok": False, "error": "mqtt_publish_failed"}

        deadline = time.monotonic() + max(0.5, wait_sec)
        got_line = ""
        assert sub.stdout is not None
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            rlist, _, _ = select.select([sub.stdout], [], [], rem)
            if rlist:
                got_line = sub.stdout.readline().strip()
                break
        sub.terminate()
        try:
            sub.wait(timeout=2)
        except subprocess.TimeoutExpired:
            sub.kill()

        if not got_line or " " not in got_line:
            swarm_protocol.update_peer_rtt(target_node, 1000.0, timed_out=True)
            return {"ok": False, "target_node": target_node, "error": "pong_timeout"}

        t_got, p_str = got_line.split(" ", 1)
        frame = json.loads(p_str)
        v_ok, v_reason = swarm_protocol.verify_frame(
            frame,
            expected_topic=t_got,
            expected_cluster_id="" if rid else cid,
            expected_ring_id=rid,
        )
        if not v_ok:
            return {"ok": False, "error": f"pong_verify_failed:{v_reason}"}
        is_ref = bool((rctx.get("master_node") or st.get("coordinator_id")) and target_node == (rctx.get("master_node") or st.get("coordinator_id")))
        metrics = swarm_protocol.record_pong(frame, is_time_reference=is_ref)
        return {"ok": True, "target_node": target_node, "ring_id": rid, **metrics}


def _peer_heavy_score(p: dict[str, Any]) -> tuple[int, float, float, float]:
    """Ranking tuple for heavy autonomous ReAct task delegation (higher is better)."""
    ct = p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {}
    idle_bonus = 1 if not (p.get("active_tasks") or []) else 0
    tps = float(ct.get("tok_per_sec") or ct.get("estimated_tok_per_sec") or 0.0)
    vram = float(ct.get("vram_gb") or 0.0)
    tier_base = float(swarm_protocol.TIER_BASE_SCORE.get(str(p.get("compute_class") or "full_compute"), 50.0))
    rtt = float(p.get("ewma_rtt_ms") if p.get("ewma_rtt_ms") is not None else 50.0)
    return (idle_bonus, tps + (vram * 0.5) + (tier_base * 0.25), vram, -rtt)


def _peer_quick_score(p: dict[str, Any]) -> tuple[int, int, float]:
    """Ranking tuple for quick zero-GPU web_search offload (higher is better)."""
    ct = p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {}
    web_ok = 1 if ct.get("web_search_ready", True) else 0
    idle_bonus = 1 if not (p.get("active_tasks") or []) else 0
    rtt = float(p.get("ewma_rtt_ms") if p.get("ewma_rtt_ms") is not None else 50.0)
    return (web_ok, idle_bonus, -rtt)


def summarize_peers_and_recommendations() -> dict[str, Any]:
    """Return live dual-ring topology, self + peer compute telemetry, and smart delegation picks."""
    st = swarm_protocol.load_swarm_state()
    self_node = swarm_protocol._local_node_id()
    self_ct = collect_compute_telemetry()
    self_tasks = _collect_local_active_tasks()
    own = st.get("own_ring") or {}
    memberships = st.get("memberships") or []
    peers_raw = swarm_protocol.list_peers()

    online_peers: list[dict[str, Any]] = []
    all_peers_out: list[dict[str, Any]] = []
    now_ts = int(time.time())
    for p in peers_raw:
        nid = str(p.get("node_id") or "")
        if not nid or nid == self_node:
            continue
        ct = p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {}
        last_seen = int(p.get("last_seen") or 0)
        age_sec = max(0, now_ts - last_seen) if last_seen else None
        p_entry = {
            "node_id": nid,
            "state": str(p.get("state") or "online"),
            "rank": p.get("rank"),
            "compute_class": str(p.get("compute_class") or "full_compute"),
            "ewma_rtt_ms": p.get("ewma_rtt_ms"),
            "last_seen_age_sec": age_sec,
            "active_tasks_count": len(p.get("active_tasks") or []),
            "active_tasks": p.get("active_tasks") or [],
            "compute_telemetry": ct,
        }
        all_peers_out.append(p_entry)
        if p_entry["state"] == "online":
            online_peers.append(p)

    # Also surface masters of foreign memberships even if they haven't heartbeated into own_ring yet
    known_low = {p["node_id"].lower() for p in all_peers_out}
    for m in memberships:
        mn = str(m.get("master_node") or "").strip()
        if mn and mn.lower() != self_node.lower() and mn.lower() not in known_low:
            entry = {
                "node_id": mn,
                "state": "online",
                "rank": 1,
                "compute_class": "full_compute",
                "ewma_rtt_ms": None,
                "last_seen_age_sec": None,
                "active_tasks_count": 0,
                "active_tasks": [],
                "compute_telemetry": {},
                "via_foreign_ring": str(m.get("ring_id") or ""),
            }
            all_peers_out.append(entry)
            online_peers.append(entry)
            known_low.add(mn.lower())

    rec_quick = None
    rec_heavy = None
    if online_peers:
        best_q = max(online_peers, key=_peer_quick_score)
        best_h = max(online_peers, key=_peer_heavy_score)
        rec_quick = best_q["node_id"]
        rec_heavy = best_h["node_id"]

    hint_parts = [
        f"Self '{self_node}': {self_ct.get('gpu_summary', 'CPU')} · model={self_ct.get('active_model') or 'n/a'} · "
        f"~{self_ct.get('estimated_tok_per_sec', 0)} tok/s ({self_ct.get('speed_tier', 'unknown')}, {self_ct.get('speed_source', 'est')}) · "
        f"{len(self_tasks)} active task(s)."
    ]
    if rec_heavy:
        bh = next((x for x in all_peers_out if x["node_id"] == rec_heavy), {})
        bh_ct = bh.get("compute_telemetry") or {}
        hint_parts.append(
            f"Best peer for heavy ReAct delegation: '{rec_heavy}' "
            f"({bh_ct.get('gpu_summary') or bh.get('compute_class')}, "
            f"model={bh_ct.get('active_model') or 'unreported'}, "
            f"~{bh_ct.get('tok_per_sec') or bh_ct.get('estimated_tok_per_sec') or '?'} tok/s, "
            f"RTT={bh.get('ewma_rtt_ms') if bh.get('ewma_rtt_ms') is not None else '?'}ms, "
            f"active={bh.get('active_tasks_count', 0)})."
        )
    if rec_quick:
        hint_parts.append(f"Best peer for fast web_search offload: '{rec_quick}'.")
    if not online_peers:
        hint_parts.append("No online peer nodes detected right now.")

    return {
        "self_node": self_node,
        "role": st.get("role", "solo"),
        "peer_tool_trust": st.get("peer_tool_trust", "full_trust"),
        "own_ring": {
            "ring_id": str(own.get("ring_id") or ""),
            "slug": str(own.get("slug") or ""),
            "broker_url": str(own.get("broker_url") or ""),
            "tls_mode": str(own.get("tls_mode") or "none"),
        },
        "memberships": [
            {
                "ring_id": str(m.get("ring_id") or ""),
                "slug": str(m.get("slug") or ""),
                "master_node": str(m.get("master_node") or ""),
                "assigned_rank": int(m.get("assigned_rank") or 2),
                "tls_mode": str(m.get("tls_mode") or "none"),
            }
            for m in memberships
        ],
        "self_compute_telemetry": self_ct,
        "self_active_tasks_count": len(self_tasks),
        "peers": all_peers_out,
        "recommended_quick_peer": rec_quick,
        "recommended_heavy_peer": rec_heavy,
        "routing_hint": " ".join(hint_parts),
    }


def _resolve_ring_for_peer(peer_node: str, ring_id: str = "", cluster_id: str = "", broker: str = "") -> dict[str, Any]:
    """Choose the best active ring context to reach `peer_node` (explicit ring_id -> own_ring -> foreign membership)."""
    if ring_id:
        return _resolve_ring_context(ring_id=ring_id, cluster_id=cluster_id, broker=broker)
    st = swarm_protocol.load_swarm_state()
    own = st.get("own_ring") or {}
    own_rid = str(own.get("ring_id") or "").upper()
    # If peer is registered in our own_ring peers table, prefer our own_ring!
    if own_rid and any(str(p.get("node_id") or "").lower() == peer_node.lower() for p in swarm_protocol.list_peers()):
        return _resolve_ring_context(ring_id=own_rid, cluster_id=cluster_id, broker=broker)
    # Otherwise check if peer is master of one of our joined foreign memberships
    for m in st.get("memberships") or []:
        if str(m.get("master_node") or "").lower() == peer_node.lower() and m.get("ring_id"):
            return _resolve_ring_context(ring_id=str(m["ring_id"]), cluster_id=cluster_id, broker=broker)
    return _resolve_ring_context(ring_id=own_rid, cluster_id=cluster_id, broker=broker)


def _daemon_handles_task_results(ring_id: str, broker: str) -> bool:
    """Return True if a live local Phase-A+ swarm_daemon is persistently subscribed to task/result for this ring."""
    caps_f = swarm_protocol._swarm_dir() / "daemon_caps.json"
    if not caps_f.is_file():
        return False
    try:
        caps = json.loads(caps_f.read_text(encoding="utf-8", errors="replace"))
        pid = int(caps.get("pid") or 0)
        if pid <= 1 or not caps.get("task_result_listener"):
            return False
        os.kill(pid, 0)
        if ring_id and caps.get("rings") and ring_id.upper() not in [str(x).upper() for x in caps["rings"]]:
            return False
        if broker and caps.get("brokers") and broker not in caps["brokers"]:
            return False
        return True
    except Exception:
        return False


def send_swarm_task_and_wait(
    *,
    kind: str,
    target_peer: str = "auto",
    query: str = "",
    max_results: int = 5,
    objective: str = "",
    reply_channel: str = "",
    delivery_mode: str = "backchannel",
    workload_class: str = "",
    require_caps: list[str] | None = None,
    is_idle_offload: bool = False,
    priority: int = 70,
    max_turns: int = 200,
    timeout_sec: int = 600,
    execution_class: str = "",
    stall_timeout_sec: int = 0,
    max_wall_sec: int = 0,
    failback_grace_sec: int = 0,
    wait_sec: float = 30.0,
    async_mode: bool = False,
    sync_grace_sec: float = 0.0,
    caller_session_dir: str = "",
    is_rescue: bool = False,
    remote: str = "origin",
    branch: str = "develop",
    restart_daemon: bool = True,
    ring_id: str = "",
    cluster_id: str = "",
    broker: str = "",
) -> dict[str, Any]:
    """Send a signed swarm task request (web_search, react_task, or code_sync) and await or track signed task/result."""
    # Fail closed if this node is already at hop_ttl == 0 inside a delegated task!
    env_ttl = os.environ.get("SWARM_HOP_TTL", "").strip()
    if env_ttl.isdigit() and int(env_ttl) <= 0:
        return {"ok": False, "error": "hop_ttl_exhausted"}

    eff_dmode = "peer_discord" if delivery_mode == "peer_discord" else "backchannel"
    eff_wc = (workload_class or "").strip().lower()
    if eff_wc or require_caps:
        try:
            import swarm_offload  # noqa: E402
            ok_v, v_err, eff_wc, req_caps_clean = swarm_offload.validate_offload_request(eff_wc or "web_research", require_caps)
            if not ok_v:
                return {"ok": False, "error": v_err}
            require_caps = req_caps_clean
        except Exception:
            pass

    peer = (target_peer or "").strip()
    if not peer or peer.lower() == "auto":
        summary = summarize_peers_and_recommendations()
        if kind == "react_task" and (eff_wc or require_caps):
            try:
                import swarm_offload  # noqa: E402
                sel = swarm_offload.select_capable_idle_peer(eff_wc or "web_research", require_caps or [], peers_summary=summary)
                peer = str(sel.get("selected_peer") or "")
                if not peer:
                    return {"ok": False, "error": sel.get("reason", "no_capable_idle_peer"), "candidates": sel.get("candidates") or []}
            except Exception:
                peer = ""
        if not peer:
            peer = str(
                summary.get("recommended_quick_peer")
                if kind == "web_search"
                else summary.get("recommended_heavy_peer")
                or ""
            )
        if not peer:
            return {"ok": False, "error": "no_online_peer_available"}
    else:
        peer = swarm_protocol.resolve_peer_canonical_id(peer)

    self_node = swarm_protocol._local_node_id()
    if peer.lower() == self_node.lower():
        hint = (
            f"You ARE '{self_node}'. Call web_search directly instead of delegating to yourself."
            if kind == "web_search"
            else f"You ARE '{self_node}'. Execute this task locally or pick another online peer via swarm_peers."
        )
        return {"ok": False, "error": "cannot_delegate_to_self", "self_node": self_node, "hint": hint}

    if reply_channel and not DISCORD_CHANNEL_ID_RE.fullmatch(reply_channel.strip()):
        return {"ok": False, "error": "invalid_reply_channel"}

    rctx = _resolve_ring_for_peer(peer, ring_id=ring_id, cluster_id=cluster_id, broker=broker)
    cid = cluster_id or str(rctx.get("slug") or "blue-lodge")
    rid = str(ring_id or rctx.get("ring_id") or "").strip().upper()
    brk = broker or str(rctx.get("broker_url") or "127.0.0.1:1883")
    base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"

    prefix = "web" if kind == "web_search" else ("sync" if kind == "code_sync" else ("rescue" if is_rescue else "task"))
    task_id = f"{prefix}_{int(time.time())}_{secrets.token_hex(4)}"
    req_topic = f"{base}/task/req/{peer}"
    res_topic = f"{base}/task/result/{self_node}/{task_id}"

    raw_ec = (execution_class or "").strip().lower()
    eff_ec = raw_ec if raw_ec in VALID_EXECUTION_CLASSES else ("failback" if is_rescue else "serial_wait")
    eff_stall = max(5, min(int(stall_timeout_sec), 3600)) if int(stall_timeout_sec or 0) > 0 else DEFAULT_STALL_TIMEOUT_SEC
    if int(max_wall_sec or 0) > 0:
        eff_wall = max(eff_stall, min(int(max_wall_sec), 14400))
    elif eff_ec == "serial_wait":
        eff_wall = max(int(timeout_sec or 600), DEFAULT_SERIAL_MAX_WALL_SEC)
    else:
        eff_wall = max(int(timeout_sec or 600), 600)
    eff_grace = max(2, min(int(failback_grace_sec), 300)) if int(failback_grace_sec or 0) > 0 else DEFAULT_FAILBACK_GRACE_SEC

    req_payload: dict[str, Any] = {
        "type": "task_req",
        "task_id": task_id,
        "kind": kind,
        "priority": max(1, min(int(priority or 70), 85)),
    }
    if is_rescue:
        req_payload["is_rescue"] = True
    if kind == "web_search":
        req_payload["query"] = (query or "").strip()[:400]
        req_payload["max_results"] = max(1, min(int(max_results or 5), 10))
        req_payload["timeout_sec"] = 25
    elif kind == "code_sync":
        if not _valid_git_ref(remote) or not _valid_git_ref(branch):
            return {"ok": False, "error": "invalid_git_ref"}
        req_payload["remote"] = remote.strip()
        req_payload["branch"] = branch.strip()
        req_payload["restart_daemon"] = bool(restart_daemon)
        req_payload["timeout_sec"] = 60
    else:
        req_payload["objective"] = (objective or "").strip()[:4000]
        req_payload["reply_channel"] = (reply_channel or "").strip() if eff_dmode == "peer_discord" else ""
        req_payload["delivery_mode"] = eff_dmode
        if eff_wc:
            req_payload["workload_class"] = eff_wc
        if is_idle_offload:
            req_payload["is_idle_offload"] = True
        req_payload["max_turns"] = _resolve_swarm_max_turns(max_turns)
        req_payload["timeout_sec"] = max(30, min(int(timeout_sec or 600), 3600))
        req_payload["execution_class"] = eff_ec
        req_payload["stall_timeout_sec"] = eff_stall
        req_payload["max_wall_sec"] = eff_wall
        req_payload["failback_grace_sec"] = eff_grace

    pub_kwargs = {
        "cluster_id": cid,
        "ring_id": rid,
        "broker": brk,
        "tls_mode": str(rctx.get("tls_mode") or ""),
        "ca_file": str(rctx.get("ca_file") or ""),
        "cert_file": str(rctx.get("cert_file") or ""),
        "key_file": str(rctx.get("key_file") or ""),
    }

    # Register tracked promise BEFORE publishing so arriving task/result frames immediately match it!
    register_pending_task(
        task_id=task_id,
        kind=kind,
        peer=peer,
        ring_id=rid,
        caller_session_dir=caller_session_dir,
        objective=objective or query or f"{remote}/{branch}",
        reply_channel=reply_channel,
        delivery_mode=eff_dmode,
        workload_class=eff_wc,
        timeout_sec=int(req_payload.get("timeout_sec") or timeout_sec or 600),
        execution_class=eff_ec,
        stall_timeout_sec=eff_stall,
        max_wall_sec=eff_wall,
    )

    if async_mode:
        ok_pub, signed = mqtt_publish_signed(req_topic, req_payload, **pub_kwargs)
        return {
            "ok": ok_pub,
            "status": "dispatched" if ok_pub else "publish_failed",
            "async_promoted": False,
            "task_id": task_id,
            "peer": peer,
            "ring_id": rid,
            "req_topic": req_topic,
            "result_topic": res_topic,
            "result_path": str(_task_results_dir() / f"{task_id}.json"),
            "seq": signed.get("seq"),
            "hint": "Use swarm_task_status or swarm_task_await(task_id) — results will also be injected automatically when they arrive.",
        }

    # Preferred zero-race path: live local swarm_daemon is persistently subscribed to task/result/{self}/#.
    # Avoids duplicate mosquitto_sub TLS handshakes AND eliminates 64-bit sliding replay_seq races!
    if _daemon_handles_task_results(rid, brk):
        ok_pub, signed = mqtt_publish_signed(req_topic, req_payload, **pub_kwargs)
        if not ok_pub:
            return {"ok": False, "task_id": task_id, "peer": peer, "error": "mqtt_publish_failed"}

        eff_poll_wait = float(sync_grace_sec) if float(sync_grace_sec) > 0.0 else float(wait_sec)
        res_path = _task_results_dir() / f"{task_id}.json"
        deadline = time.monotonic() + max(0.5, eff_poll_wait)
        while time.monotonic() < deadline:
            if res_path.is_file():
                try:
                    data = json.loads(res_path.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(data, dict) and data.get("task_id") == task_id:
                        return data
                except Exception:
                    pass
            time.sleep(min(0.12, max(0.03, deadline - time.monotonic())))

        if float(sync_grace_sec) > 0.0:
            return {
                "ok": True,
                "status": "dispatched",
                "async_promoted": True,
                "task_id": task_id,
                "kind": kind,
                "peer": peer,
                "ring_id": rid,
                "result_path": str(res_path),
                "seq": signed.get("seq"),
                "hint": (
                    f"Peer '{peer}' is executing '{task_id}' asynchronously (still running after {int(sync_grace_sec)}s grace). "
                    f"Continue parallel steps now — the result will be injected automatically on a future turn, "
                    f"or call swarm_task_status / swarm_task_await(task_id='{task_id}') when ready."
                ),
            }
        return {
            "ok": False,
            "task_id": task_id,
            "peer": peer,
            "ring_id": rid,
            "error": f"task_result_timeout_after_{int(wait_sec)}s",
        }

    # Standalone fallback (no live Phase-A+ daemon): ephemeral mosquitto_sub -C 1
    with mosquitto_secure_env(
        "mosquitto_sub",
        broker=brk,
        tls_mode=str(rctx.get("tls_mode") or ""),
        ca_file=str(rctx.get("ca_file") or ""),
        cert_file=str(rctx.get("cert_file") or ""),
        key_file=str(rctx.get("key_file") or ""),
    ) as sub_env:
        sub = subprocess.Popen(
            ["mosquitto_sub", "-v", "-C", "1", "-t", res_topic],
            env=sub_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.18)
        ok_pub, signed = mqtt_publish_signed(req_topic, req_payload, **pub_kwargs)
        if not ok_pub:
            sub.terminate()
            return {"ok": False, "task_id": task_id, "peer": peer, "error": "mqtt_publish_failed"}

        eff_sub_wait = float(sync_grace_sec) if float(sync_grace_sec) > 0.0 else float(wait_sec)
        deadline = time.monotonic() + max(1.0, eff_sub_wait)
        got_line = ""
        assert sub.stdout is not None
        while time.monotonic() < deadline:
            rem = max(0.05, min(1.0, deadline - time.monotonic()))
            rlist, _, _ = select.select([sub.stdout], [], [], rem)
            if rlist:
                got_line = sub.stdout.readline().strip()
                if got_line:
                    break
        sub.terminate()
        try:
            sub.wait(timeout=2)
        except subprocess.TimeoutExpired:
            sub.kill()

        if not got_line or " " not in got_line:
            if float(sync_grace_sec) > 0.0:
                return {
                    "ok": True,
                    "status": "dispatched",
                    "async_promoted": True,
                    "task_id": task_id,
                    "kind": kind,
                    "peer": peer,
                    "ring_id": rid,
                    "result_path": str(_task_results_dir() / f"{task_id}.json"),
                    "seq": signed.get("seq"),
                    "hint": f"Dispatched async task '{task_id}' to '{peer}' (grace window elapsed).",
                }
            return {
                "ok": False,
                "task_id": task_id,
                "peer": peer,
                "ring_id": rid,
                "error": f"task_result_timeout_after_{int(wait_sec)}s",
            }

        t_got, p_str = got_line.split(" ", 1)
        try:
            frame = json.loads(p_str)
        except Exception:
            return {"ok": False, "task_id": task_id, "peer": peer, "error": "invalid_result_json"}

        v_ok, v_reason = swarm_protocol.verify_frame(
            frame,
            expected_topic=t_got,
            expected_cluster_id="" if rid else cid,
            expected_ring_id=rid,
        )
        if not v_ok:
            return {"ok": False, "task_id": task_id, "peer": peer, "error": f"result_verify_failed:{v_reason}"}

        norm = _normalize_task_result_frame(task_id, frame, peer=peer, ring_id=rid, kind=kind)
        rec_info = record_task_result(task_id, norm, from_daemon=False)
        if isinstance(rec_info, dict):
            if rec_info.get("artifact_path"):
                norm["artifact_path"] = rec_info["artifact_path"]
            if rec_info.get("discord_posted") is not None:
                norm["discord_posted"] = bool(rec_info["discord_posted"])
        return norm


def dispatch_react_task(
    *,
    objective: str,
    peer: str = "auto",
    reply_channel: str = "",
    delivery_mode: str = "backchannel",
    priority: int = 40,
    timeout_sec: int = 900,
    execution_class: str = "serial_wait",
    workload_class: str = "",
    require_caps: list[str] | None = None,
    is_idle_offload: bool = False,
    wait_for_completion: bool = True,
    async_mode: bool = False,
) -> dict[str, Any]:
    """Convenience wrapper for swarm_offload.py -> send_swarm_task_and_wait(kind='react_task')."""
    return send_swarm_task_and_wait(
        kind="react_task",
        target_peer=peer,
        objective=objective,
        reply_channel=reply_channel,
        delivery_mode=delivery_mode,
        workload_class=workload_class,
        require_caps=require_caps,
        is_idle_offload=is_idle_offload,
        priority=priority,
        timeout_sec=timeout_sec,
        execution_class=execution_class,
        wait_sec=float(timeout_sec) + 20.0,
        async_mode=(async_mode or not wait_for_completion),
    )


def sync_fleet_peers(
    *,
    target_peer: str = "all",
    remote: str = "origin",
    branch: str = "develop",
    restart_daemon: bool = True,
    wait_sec: float = 60.0,
    ring_id: str = "",
    cluster_id: str = "",
    broker: str = "",
) -> dict[str, Any]:
    """Dispatch signed code_sync requests to one peer or concurrently across all online peers."""
    from concurrent.futures import ThreadPoolExecutor

    tp = (target_peer or "all").strip()
    if tp.lower() != "all":
        res = send_swarm_task_and_wait(
            kind="code_sync",
            target_peer=tp,
            remote=remote,
            branch=branch,
            restart_daemon=restart_daemon,
            wait_sec=wait_sec,
            ring_id=ring_id,
            cluster_id=cluster_id,
            broker=broker,
        )
        return {
            "ok": bool(res.get("ok")),
            "target": tp,
            "synced_count": 1 if res.get("ok") else 0,
            "failed_count": 0 if res.get("ok") else 1,
            "results": [res],
        }

    summary = summarize_peers_and_recommendations()
    online = [p["node_id"] for p in (summary.get("peers") or []) if p.get("state") == "online" and p.get("node_id")]
    if not online:
        return {"ok": False, "error": "no_online_peers", "synced_count": 0, "failed_count": 0, "results": []}

    def _one(nid: str) -> dict[str, Any]:
        return send_swarm_task_and_wait(
            kind="code_sync",
            target_peer=nid,
            remote=remote,
            branch=branch,
            restart_daemon=restart_daemon,
            wait_sec=wait_sec,
            ring_id=ring_id,
            cluster_id=cluster_id,
            broker=broker,
        )

    with ThreadPoolExecutor(max_workers=min(8, len(online))) as ex:
        results = list(ex.map(_one, online))
    synced = sum(1 for r in results if r.get("ok"))
    failed = len(results) - synced
    return {
        "ok": failed == 0 and synced > 0,
        "target": "all",
        "synced_count": synced,
        "failed_count": failed,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Blue Lodge Swarm Control-Plane & Agent-Mesh Daemon")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--cluster-id", default="")
    p_srv.add_argument("--broker", default="")

    p_ann = sub.add_parser("announce")
    p_ann.add_argument("--cluster-id", default="")
    p_ann.add_argument("--ring-id", default="")
    p_ann.add_argument("--broker", default="")

    p_ping = sub.add_parser("ping")
    p_ping.add_argument("--target", required=True)
    p_ping.add_argument("--wait", type=float, default=5.0)
    p_ping.add_argument("--cluster-id", default="")
    p_ping.add_argument("--ring-id", default="")
    p_ping.add_argument("--broker", default="")

    p_rec = sub.add_parser("recruit-send")
    p_rec.add_argument("--target", required=True)
    p_rec.add_argument("--timeout", type=int, default=120)
    p_rec.add_argument("--reason", default="Operator requested swarm collaboration")
    p_rec.add_argument("--cluster-id", default="")
    p_rec.add_argument("--ring-id", default="")
    p_rec.add_argument("--broker", default="")

    p_chat = sub.add_parser("chat-send")
    p_chat.add_argument("--message", required=True)
    p_chat.add_argument("--to", default="", help="Optional target node_id for direct message; empty = broadcast")
    p_chat.add_argument("--agent", default="antigravity")
    p_chat.add_argument("--thread-id", default="", help="Existing dialogue thread_id to continue (auto-generated if omitted)")
    p_chat.add_argument("--in-reply-to", type=int, default=None, help="Prior frame seq this message replies to")
    p_chat.add_argument("--turn-index", type=int, default=1, help="Monotonic turn index within thread (1..max_messages)")
    p_chat.add_argument("--max-messages", type=int, default=None, help="Hard message ceiling for this thread (2..32)")
    p_chat.add_argument("--intent", default="question", help="Dialogue intent: checkin|question|peer_review|debate|handoff|reflection|ack|closure")
    p_chat.add_argument("--urgency", default="batch", help="Canonical wake urgency: passive|batch|wake")
    p_chat.add_argument("--no-reply", dest="no_reply", action="store_true", help="Set expects_reply=false explicitly")
    p_chat.add_argument("--topic-tag", default="general", help="Short topic tag (e.g. architecture, trading, checkin)")
    p_chat.add_argument("--template", default="", help="Optional constructive dialogue template from swarm_dialogues.json")
    p_chat.add_argument("--context-ref", action="append", default=None, help="Verifiable anchor (commit:sha, file path, URL); repeatable")
    p_chat.add_argument("--cluster-id", default="")
    p_chat.add_argument("--ring-id", default="")
    p_chat.add_argument("--broker", default="")

    p_in = sub.add_parser("chat-inbox")
    p_in.add_argument("--limit", type=int, default=20)
    p_in.add_argument("--since-hlc-ms", type=int, default=0)

    p_dc = sub.add_parser("dialogue-config")
    p_dc.add_argument("--set", dest="set_items", action="append", default=None, help="Update hyperparameter KEY=VAL (repeatable)")
    p_dc.add_argument("--reset", action="store_true", help="Reset all dialogue hyperparameters to defaults")

    p_dt = sub.add_parser("dialogue-threads")
    p_dt.add_argument("--thread-id", default="", help="Optional thread_id to include full turn transcript")
    p_dt.add_argument("--limit", type=int, default=20)

    p_ds = sub.add_parser("dialogue-sweep")
    p_ds.add_argument("--force", action="store_true")

    p_dck = sub.add_parser("dialogue-checkin")
    p_dck.add_argument("--peer", default="auto")
    p_dck.add_argument("--force", action="store_true")

    p_dcl = sub.add_parser("dialogue-close")
    p_dcl.add_argument("--thread-id", required=True)

    p_dmu = sub.add_parser("dialogue-mute")
    p_dmu.add_argument("--thread-id", required=True)

    p_dam = sub.add_parser("dialogue-approve-memory")
    p_dam.add_argument("--thread-id", required=True)

    sub.add_parser("curiosity-status")

    p_cq = sub.add_parser("curiosity-queue")
    p_cq.add_argument("--limit", type=int, default=20)

    sub.add_parser("curiosity-mine")

    p_csd = sub.add_parser("curiosity-seed")
    p_csd.add_argument("--topic", required=True)
    p_csd.add_argument("--template", default="hypothesis_debate")
    p_csd.add_argument("--peer", default="auto")
    p_csd.add_argument("--topic-tag", default="curiosity")
    p_csd.add_argument("--context-ref", action="append", default=None)

    p_crn = sub.add_parser("curiosity-run")
    p_crn.add_argument("--force", action="store_true")
    p_crn.add_argument("--peer", default="auto")

    p_cpf = sub.add_parser("curiosity-profile")
    p_cpf.add_argument("--profile", required=True, help="rhythmic|high_activity|balanced_shift|circadian|off")

    sub.add_parser("curiosity-pause")
    sub.add_parser("curiosity-resume")

    p_ctr = sub.add_parser("curiosity-traces")
    p_ctr.add_argument("--limit", type=int, default=20)

    p_cpc = sub.add_parser("curiosity-pace")
    p_cpc.add_argument("--interval-sec", type=int, default=None)
    p_cpc.add_argument("--dwell-sec", type=int, default=None)
    p_cpc.add_argument("--daily-budget", type=int, default=None)
    p_cpc.add_argument("--sweep-sec", type=int, default=None)
    p_cpc.add_argument("--wake-cooldown-sec", type=int, default=None)
    p_cpc.add_argument("--checkin-sec", type=int, default=None)
    p_cpc.add_argument("--reset", action="store_true")

    p_pl = sub.add_parser("proposals-list")
    p_pl.add_argument("--status", default="all")
    p_pl.add_argument("--limit", type=int, default=30)

    p_ps = sub.add_parser("proposals-show")
    p_ps.add_argument("--key", required=True)

    p_pa = sub.add_parser("proposals-accept")
    p_pa.add_argument("--key", required=True)
    p_pa.add_argument("--worker", default="")
    p_pa.add_argument("--model", default="")
    p_pa.add_argument("--approved-by", default="operator")

    p_pr = sub.add_parser("proposals-reject")
    p_pr.add_argument("--key", required=True)
    p_pr.add_argument("--reason", default="")
    p_pr.add_argument("--rejected-by", default="operator")

    p_pc = sub.add_parser("proposals-config")
    p_pc.add_argument("--set", action="append", dest="pairs", default=None, help="KEY=VALUE")
    p_pc.add_argument("--reset", action="store_true")

    sub.add_parser("offload-status")

    p_oc = sub.add_parser("offload-config")
    p_oc.add_argument("--set", action="append", dest="pairs", default=None, help="KEY=VALUE")
    p_oc.add_argument("--reset", action="store_true")

    p_or = sub.add_parser("offload-run")
    p_or.add_argument("--objective", required=True)
    p_or.add_argument("--workload-class", dest="workload_class", default="web_research")
    p_or.add_argument("--require-cap", action="append", dest="require_caps", default=None)
    p_or.add_argument("--reply-channel", default="")
    p_or.add_argument("--output", default="")
    p_or.add_argument("--execution-class", default="")
    p_or.add_argument("--timeout-sec", type=int, default=0)
    p_or.add_argument("--peer", default="auto")
    p_or.add_argument("--cron", action="store_true")

    p_oe = sub.add_parser("offload-enqueue")
    p_oe.add_argument("--objective", required=True)
    p_oe.add_argument("--workload-class", dest="workload_class", default="web_research")
    p_oe.add_argument("--require-cap", action="append", dest="require_caps", default=None)
    p_oe.add_argument("--reply-channel", default="")
    p_oe.add_argument("--output", default="")
    p_oe.add_argument("--priority", type=int, default=35)
    p_oe.add_argument("--execution-class", default="failback")

    sub.add_parser("peers-summary")

    p_ws = sub.add_parser("task-web-search")
    p_ws.add_argument("--query", required=True)
    p_ws.add_argument("--peer", default="auto")
    p_ws.add_argument("--max-results", type=int, default=5)
    p_ws.add_argument("--wait", type=float, default=30.0)
    p_ws.add_argument("--ring-id", default="")
    p_ws.add_argument("--cluster-id", default="")
    p_ws.add_argument("--broker", default="")

    p_del = sub.add_parser("task-delegate")
    p_del.add_argument("--objective", required=True)
    p_del.add_argument("--peer", default="auto")
    p_del.add_argument("--reply-channel", default="")
    p_del.add_argument("--delivery-mode", choices=["backchannel", "peer_discord"], default="backchannel")
    p_del.add_argument("--workload-class", default="")
    p_del.add_argument("--require-cap", action="append", dest="require_caps", default=None)
    p_del.add_argument("--priority", type=int, default=70)
    p_del.add_argument("--max-turns", type=int, default=200)
    p_del.add_argument("--timeout-sec", type=int, default=600)
    p_del.add_argument("--execution-class", choices=list(VALID_EXECUTION_CLASSES), default="", help="serial_wait (queue cooperatively up to 2h) or failback (yield back to origin if preempted)")
    p_del.add_argument("--stall-timeout", type=int, default=0, help="Active-GPU stall abort timeout in seconds (default 900; paused while queued in FIFO)")
    p_del.add_argument("--max-wall", type=int, default=0, help="Hard wall-clock ceiling in seconds (default 7200 for serial_wait)")
    p_del.add_argument("--failback-grace", type=int, default=0, help="Seconds failback class waits before yielding to origin (default 30)")
    p_del.add_argument("--wait", type=float, default=615.0)
    p_del.add_argument("--sync-grace", type=float, default=0.0, help="Grace seconds to wait inline before auto-promoting to async promise (e.g. 15)")
    p_del.add_argument("--session-dir", default="", help="Active caller session workspace for live .swarm_results_inbox.jsonl injection")
    p_del.add_argument("--async", dest="async_mode", action="store_true")
    p_del.add_argument("--rescue", dest="is_rescue", action="store_true")
    p_del.add_argument("--ring-id", default="")
    p_del.add_argument("--cluster-id", default="")
    p_del.add_argument("--broker", default="")

    p_tst = sub.add_parser("task-status")
    p_tst.add_argument("--task-id", default="")

    p_taw = sub.add_parser("task-await")
    p_taw.add_argument("--task-id", required=True)
    p_taw.add_argument("--wait", type=float, default=600.0)

    p_cs = sub.add_parser("task-code-sync")
    p_cs.add_argument("--peer", default="all")
    p_cs.add_argument("--remote", default="origin")
    p_cs.add_argument("--branch", default="develop")
    p_cs.add_argument("--no-restart", dest="restart_daemon", action="store_false")
    p_cs.add_argument("--wait", type=float, default=60.0)
    p_cs.add_argument("--ring-id", default="")
    p_cs.add_argument("--cluster-id", default="")
    p_cs.add_argument("--broker", default="")

    p_dk = sub.add_parser("init-deploy-key")
    p_dk.add_argument("--force", action="store_true")

    args = p.parse_args(argv)
    st = swarm_protocol.load_swarm_state()

    if args.cmd == "serve":
        return serve_daemon(args.cluster_id, args.broker)

    if args.cmd == "peers-summary":
        print(json.dumps(summarize_peers_and_recommendations(), indent=2))
        return 0

    if args.cmd == "task-web-search":
        res = send_swarm_task_and_wait(
            kind="web_search",
            target_peer=args.peer,
            query=args.query,
            max_results=args.max_results,
            wait_sec=args.wait,
            ring_id=args.ring_id,
            cluster_id=args.cluster_id,
            broker=args.broker,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "task-delegate":
        eff_wait = max(float(args.wait), float(args.timeout_sec) + 10.0)
        res = send_swarm_task_and_wait(
            kind="react_task",
            target_peer=args.peer,
            objective=args.objective,
            reply_channel=args.reply_channel,
            delivery_mode=args.delivery_mode,
            workload_class=args.workload_class,
            require_caps=args.require_caps,
            priority=args.priority,
            max_turns=args.max_turns,
            timeout_sec=args.timeout_sec,
            execution_class=args.execution_class,
            stall_timeout_sec=args.stall_timeout,
            max_wall_sec=args.max_wall,
            failback_grace_sec=args.failback_grace,
            wait_sec=eff_wait,
            async_mode=bool(args.async_mode),
            sync_grace_sec=float(args.sync_grace),
            caller_session_dir=args.session_dir,
            is_rescue=bool(args.is_rescue),
            ring_id=args.ring_id,
            cluster_id=args.cluster_id,
            broker=args.broker,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "task-status":
        res = get_task_status(args.task_id)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "task-await":
        res = await_task_result(args.task_id, timeout_sec=args.wait)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "task-code-sync":
        res = sync_fleet_peers(
            target_peer=args.peer,
            remote=args.remote,
            branch=args.branch,
            restart_daemon=bool(args.restart_daemon),
            wait_sec=args.wait,
            ring_id=args.ring_id,
            cluster_id=args.cluster_id,
            broker=args.broker,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "init-deploy-key":
        res = init_deploy_key(force=bool(args.force))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "announce":
        rctx = _resolve_ring_context(ring_id=args.ring_id, cluster_id=args.cluster_id, broker=args.broker)
        cid = args.cluster_id or rctx.get("slug") or st.get("cluster_id") or "blue-lodge"
        rid = (args.ring_id or str(rctx.get("ring_id") or "")).strip().upper()
        brk = args.broker or rctx.get("broker_url") or st.get("broker") or "127.0.0.1:1883"
        base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
        # Load swarm-safe endpoint manifest
        eps = []
        ep_store = LODGE_DIR / "lib" / "core" / "endpoints_store.py"
        if ep_store.is_file():
            r = subprocess.run([sys.executable, str(ep_store), "swarm-manifest"], capture_output=True, text=True, check=False)
            if r.returncode == 0:
                try:
                    eps = json.loads(r.stdout).get("endpoints", [])
                except Exception:
                    eps = []
        ct_snap = collect_compute_telemetry(force=True)
        ok, frame = mqtt_publish_signed(
            f"{base}/announce",
            {
                "type": "announce",
                "compute_class": ct_snap.get("compute_class", os.environ.get("LODGE_COMPUTE_CLASS", "full_compute")),
                "compute_telemetry": ct_snap,
                "transport": st.get("transport", "hybrid"),
                "tls_mode": rctx.get("tls_mode") or st.get("tls_mode", "none"),
                "endpoints": eps,
            },
            cluster_id=cid,
            ring_id=rid,
            broker=brk,
        )
        print(json.dumps({"ok": ok, "cluster_id": cid, "ring_id": rid, "addr": frame.get("addr", ""), "endpoint_count": len(eps), "compute_telemetry": ct_snap, "seq": frame.get("seq")}))
        return 0 if ok else 1

    if args.cmd == "ping":
        target = swarm_protocol.resolve_peer_canonical_id(args.target)
        res = send_ping_and_wait(target, wait_sec=args.wait, cluster_id=args.cluster_id, broker=args.broker, ring_id=args.ring_id)
        print(json.dumps(res))
        return 0 if res.get("ok") else 1

    if args.cmd == "recruit-send":
        target = swarm_protocol.resolve_peer_canonical_id(args.target)
        rctx = _resolve_ring_context(ring_id=args.ring_id, cluster_id=args.cluster_id, broker=args.broker)
        cid = args.cluster_id or rctx.get("slug") or st.get("cluster_id") or "blue-lodge"
        rid = (args.ring_id or str(rctx.get("ring_id") or "")).strip().upper()
        brk = args.broker or rctx.get("broker_url") or st.get("broker") or "127.0.0.1:1883"
        base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
        topic = f"{base}/recruit/{target}"
        ok, frame = mqtt_publish_signed(
            topic,
            {
                "type": "recruit",
                "from_node": swarm_protocol._local_node_id(),
                "target_node": target,
                "cluster_id": cid,
                "broker": brk,
                "reason": args.reason,
                "timeout_sec": args.timeout,
                "transport": st.get("transport", "hybrid"),
                "tls_mode": rctx.get("tls_mode") or st.get("tls_mode", "none"),
            },
            cluster_id=cid,
            ring_id=rid,
            broker=brk,
        )
        print(json.dumps({"ok": ok, "topic": topic, "target": target, "ring_id": rid, "seq": frame.get("seq")}))
        return 0 if ok else 1

    if args.cmd == "chat-send":
        to_canon = swarm_protocol.resolve_peer_canonical_id(args.to) if args.to else ""
        rctx = _resolve_ring_for_peer(to_canon, ring_id=args.ring_id, cluster_id=args.cluster_id, broker=args.broker) if to_canon else _resolve_ring_context(ring_id=args.ring_id, cluster_id=args.cluster_id, broker=args.broker)
        cid = args.cluster_id or rctx.get("slug") or st.get("cluster_id") or "blue-lodge"
        rid = (args.ring_id or str(rctx.get("ring_id") or "")).strip().upper()
        brk = args.broker or rctx.get("broker_url") or st.get("broker") or "127.0.0.1:1883"
        base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
        topic = f"{base}/agent/direct/{to_canon}" if to_canon else f"{base}/agent/chat"
        payload = swarm_dialogue.build_dialogue_payload(
            message=args.message,
            to=to_canon or "all",
            agent=args.agent,
            thread_id=args.thread_id,
            in_reply_to=args.in_reply_to,
            turn_index=args.turn_index,
            max_thread_messages=args.max_messages,
            intent=args.intent,
            urgency=args.urgency,
            expects_reply=False if args.no_reply else None,
            topic_tag=args.topic_tag,
            template=args.template,
            context_refs=args.context_ref,
        )
        ok, frame = mqtt_publish_signed(
            topic,
            payload,
            cluster_id=cid,
            ring_id=rid,
            broker=brk,
            tls_mode=str(rctx.get("tls_mode") or ""),
            ca_file=str(rctx.get("ca_file") or ""),
            cert_file=str(rctx.get("cert_file") or ""),
            key_file=str(rctx.get("key_file") or ""),
        )
        if ok:
            rec_frame = dict(frame)
            rec_frame.setdefault("sender", swarm_protocol._local_node_id())
            swarm_dialogue.record_dialogue_turn(
                direction="outbound",
                frame=rec_frame,
                ring_id=rid,
                topic=topic,
                channel="direct" if to_canon else "broadcast",
            )
        print(json.dumps({
            "ok": ok,
            "topic": topic,
            "ring_id": rid,
            "thread_id": payload["thread_id"],
            "turn_index": payload["turn_index"],
            "max_thread_messages": payload["max_thread_messages"],
            "intent": payload["intent"],
            "urgency": payload["urgency"],
            "expects_reply": payload["expects_reply"],
            "topic_tag": payload["topic_tag"],
            "addr": frame.get("addr", ""),
            "qos_tag": frame.get("qos_tag", ""),
            "sender": frame.get("sender"),
            "hlc": frame.get("hlc"),
            "seq": frame.get("seq"),
        }))
        return 0 if ok else 1

    if args.cmd == "chat-inbox":
        msgs = read_inbox(limit=args.limit, since_hlc_ms=args.since_hlc_ms)
        print(json.dumps({"count": len(msgs), "messages": msgs}))
        return 0

    if args.cmd == "dialogue-config":
        if args.reset:
            cfg = swarm_dialogue.reset_dialogue_config()
        elif args.set_items:
            patch: dict[str, Any] = {}
            for item in args.set_items:
                if "=" not in item:
                    continue
                k, v = item.split("=", 1)
                patch[k.strip()] = v.strip()
            cfg = swarm_dialogue.update_dialogue_config(patch)
        else:
            cfg = swarm_dialogue.load_dialogue_config()
        print(json.dumps({"ok": True, "config": cfg}, indent=2))
        return 0

    if args.cmd == "dialogue-threads":
        if args.thread_id:
            turns = swarm_dialogue.read_thread_turns(args.thread_id)
            meta_list = [t for t in swarm_dialogue.list_threads(limit=100) if t.get("thread_id") == args.thread_id]
            print(json.dumps({"ok": True, "thread_id": args.thread_id, "thread": meta_list[0] if meta_list else None, "turn_count": len(turns), "turns": turns}, indent=2))
            return 0
        items = swarm_dialogue.list_threads(limit=args.limit)
        print(json.dumps({"ok": True, "count": len(items), "threads": items}, indent=2))
        return 0

    if args.cmd == "dialogue-sweep":
        res = swarm_dialogue.sweep_pending_threads(force=bool(args.force))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dialogue-checkin":
        res = swarm_dialogue.maybe_run_periodic_checkin(target_peer=args.peer, force=bool(args.force))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dialogue-close":
        res = swarm_dialogue.set_thread_status(args.thread_id, "closed")
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dialogue-mute":
        res = swarm_dialogue.set_thread_status(args.thread_id, "muted")
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dialogue-approve-memory":
        res = swarm_dialogue.approve_pending_memory(args.thread_id)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "curiosity-status":
        import swarm_curiosity  # noqa: E402
        print(json.dumps(swarm_curiosity.get_curiosity_status(), indent=2))
        return 0

    if args.cmd == "curiosity-queue":
        import swarm_curiosity  # noqa: E402
        st_c = swarm_curiosity.get_curiosity_status()
        lim = max(1, min(int(args.limit), 100))
        print(json.dumps({
            "ok": True,
            "profile": st_c["profile"],
            "pending_count": st_c["pending_count"],
            "pending": st_c["pending"][:lim],
            "history": st_c["history"][:lim],
        }, indent=2))
        return 0

    if args.cmd == "curiosity-mine":
        import swarm_curiosity  # noqa: E402
        res = swarm_curiosity.mine_curiosity_sparks()
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "curiosity-seed":
        import swarm_curiosity  # noqa: E402
        res = swarm_curiosity.seed_spark(
            args.topic,
            source="operator",
            template=args.template,
            peer=args.peer,
            topic_tag=args.topic_tag,
            context_refs=args.context_ref,
            salience=1.0,
            force=True,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "curiosity-run":
        import swarm_curiosity  # noqa: E402
        res = swarm_curiosity.maybe_run_curiosity_cycle(force=bool(args.force), target_peer=args.peer)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "curiosity-profile":
        import swarm_curiosity  # noqa: E402
        res = swarm_curiosity.set_schedule_profile(args.profile)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "curiosity-pause":
        import swarm_curiosity  # noqa: E402
        cfg = swarm_curiosity.update_curiosity_config({"paused": True})
        print(json.dumps({"ok": True, "paused": True, "config": cfg}, indent=2))
        return 0

    if args.cmd == "curiosity-resume":
        import swarm_curiosity  # noqa: E402
        cur = swarm_curiosity.load_curiosity_config()
        patch = {"paused": False}
        if cur.get("profile") == "off":
            patch["profile"] = "rhythmic"
        cfg = swarm_curiosity.update_curiosity_config(patch)
        print(json.dumps({"ok": True, "paused": False, "config": cfg}, indent=2))
        return 0

    if args.cmd == "curiosity-traces":
        import swarm_curiosity  # noqa: E402
        traces = swarm_curiosity.list_recent_traces(limit=max(1, min(int(args.limit), 100)))
        print(json.dumps({"ok": True, "count": len(traces), "traces": traces}, indent=2))
        return 0

    if args.cmd == "curiosity-pace":
        import swarm_curiosity  # noqa: E402
        c_patch: dict[str, Any] = {}
        d_patch: dict[str, Any] = {}
        if args.reset:
            c_patch = {
                "interval_sec_override": 0,
                "gpu_idle_dwell_override": 0,
                "daily_turn_budget_override": 0,
            }
            d_patch = {
                "sweep_interval_sec": swarm_dialogue.DEFAULT_DIALOGUE_CONFIG["sweep_interval_sec"],
                "wake_cooldown_sec": swarm_dialogue.DEFAULT_DIALOGUE_CONFIG["wake_cooldown_sec"],
                "checkin_interval_sec": swarm_dialogue.DEFAULT_DIALOGUE_CONFIG["checkin_interval_sec"],
            }
        else:
            if args.interval_sec is not None:
                c_patch["interval_sec_override"] = int(args.interval_sec)
            if args.dwell_sec is not None:
                c_patch["gpu_idle_dwell_override"] = int(args.dwell_sec)
            if args.daily_budget is not None:
                c_patch["daily_turn_budget_override"] = int(args.daily_budget)
            if args.sweep_sec is not None:
                d_patch["sweep_interval_sec"] = int(args.sweep_sec)
            if args.wake_cooldown_sec is not None:
                d_patch["wake_cooldown_sec"] = int(args.wake_cooldown_sec)
            if args.checkin_sec is not None:
                d_patch["checkin_interval_sec"] = int(args.checkin_sec)
        c_cfg = swarm_curiosity.update_curiosity_config(c_patch) if c_patch else swarm_curiosity.load_curiosity_config()
        d_cfg = swarm_dialogue.update_dialogue_config(d_patch) if d_patch else swarm_dialogue.load_dialogue_config()
        print(json.dumps({
            "ok": True,
            "curiosity_config": c_cfg,
            "dialogue_config": d_cfg,
            "effective_profile": c_cfg.get("active_profile_spec") or {},
        }, indent=2))
        return 0

    if args.cmd == "proposals-list":
        import swarm_proposals  # noqa: E402
        res = swarm_proposals.list_proposals(status_filter=args.status, limit=args.limit)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "proposals-show":
        import swarm_proposals  # noqa: E402
        res = swarm_proposals.get_proposal(args.key)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "proposals-accept":
        import swarm_proposals  # noqa: E402
        res = swarm_proposals.accept_proposal(
            args.key,
            worker_backend=args.worker,
            agy_model=getattr(args, "model", ""),
            approved_by=args.approved_by,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "proposals-reject":
        import swarm_proposals  # noqa: E402
        res = swarm_proposals.reject_proposal(
            args.key,
            reason=args.reason,
            rejected_by=args.rejected_by,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "proposals-config":
        import swarm_proposals  # noqa: E402
        if args.reset:
            cfg = swarm_proposals.update_proposal_config(dict(swarm_proposals.DEFAULT_PROPOSAL_CONFIG))
        elif args.pairs:
            patch: dict[str, Any] = {}
            for pair in args.pairs:
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    patch[k.strip()] = v.strip()
            cfg = swarm_proposals.update_proposal_config(patch)
        else:
            cfg = swarm_proposals.load_proposal_config()
        agy_ok, agy_reason, agy_info = swarm_proposals.check_agy_guardrails(cfg=cfg)
        print(json.dumps({
            "ok": True,
            "config": cfg,
            "agy_ready": agy_ok,
            "agy_status_reason": agy_reason,
            "agy_guardrails": agy_info,
        }, indent=2))
        return 0

    if args.cmd == "offload-status":
        import swarm_offload  # noqa: E402
        print(json.dumps(swarm_offload.get_offload_status(), indent=2))
        return 0

    if args.cmd == "offload-config":
        import swarm_offload  # noqa: E402
        if args.reset:
            cfg = swarm_offload.update_offload_config(dict(swarm_offload.DEFAULT_OFFLOAD_CONFIG))
        elif args.pairs:
            patch = {}
            for pair in args.pairs:
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    patch[k.strip()] = v.strip()
            cfg = swarm_offload.update_offload_config(patch)
        else:
            cfg = swarm_offload.load_offload_config()
        print(json.dumps({"ok": True, "config": cfg}, indent=2))
        return 0

    if args.cmd == "offload-run":
        import swarm_offload  # noqa: E402
        caps: list[str] = []
        for item in (args.require_caps or []):
            caps.extend([c.strip() for c in str(item).split(",") if c.strip()])
        res = swarm_offload.run_offload_task(
            objective=args.objective,
            workload_class=args.workload_class,
            require_caps=caps,
            origin_reply_channel=args.reply_channel,
            output_path=args.output,
            execution_class=args.execution_class,
            timeout_sec=args.timeout_sec,
            prefer_peer=args.peer,
            is_cron=bool(args.cron),
        )
        print(json.dumps(res, indent=2))
        if res.get("ok"):
            return 0
        return 2 if res.get("fallback_local") else 1

    if args.cmd == "offload-enqueue":
        import swarm_offload  # noqa: E402
        caps = []
        for item in (args.require_caps or []):
            caps.extend([c.strip() for c in str(item).split(",") if c.strip()])
        res = swarm_offload.enqueue_offload_item(
            objective=args.objective,
            workload_class=args.workload_class,
            require_caps=caps,
            origin_reply_channel=args.reply_channel,
            output_path=args.output,
            priority=args.priority,
            execution_class=args.execution_class,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
