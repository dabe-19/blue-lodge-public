#!/usr/bin/env python3
"""Blue Lodge Unified Named Endpoint & 4-Class Node Registry (.george/endpoints.json v2).

Manages:
  - 4-Class Node Hierarchy:
      full_compute        — Dedicated workstation/laptop GPU node (shares GPU w/ swarm)
      hybrid_edge         — Mobile/SBC with local small model (E2B/E4B) + remote escalation
      thin_client         — Zero-GPU SBC/VM relying 100% on remote/swarm/cloud endpoints
      standalone_endpoint — Headless inference-only server shared across the swarm
  - Arbitrary named endpoints (breaking the 4-tier ceiling while preserving tier_hint 0..3)
    across kinds: local_managed | standalone_shared | swarm_peer | cloud_api
  - Optional mTLS config (ca_file, cert_file, key_file) and secret_ref Bearer auth
    (secrets live ONLY in .george/keys.conf mode 0600, NEVER in endpoints.json or API output)
  - Objective Responsibility Matrix + Experiment Profiles + Session Pin + 1-Click Rollback
  - Write-through backward-compatible sync to .george/endpoints.conf for legacy callers

Stdlib only. Atomic file writes. Never prints secret values.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

COMPUTE_CLASSES = ("full_compute", "hybrid_edge", "thin_client", "standalone_endpoint")
ENDPOINT_KINDS = ("local_managed", "standalone_shared", "swarm_peer", "cloud_api")
PROVIDERS = ("llama.cpp", "ollama", "vllm", "lmstudio", "openrouter", "openai-compat", "metal-mlx")
CONCURRENCY_MODES = ("exclusive_1slot", "multi_slot", "cloud_concurrent")
RECRUIT_POLICIES = ("ask_operator", "auto_accept", "manual_only")
TRANSPORTS = ("mqtt_tcp", "mqtt_tls", "mqtt_mtls", "http_direct")

ID_RX = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
SECRET_REF_RX = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
OBJ_RX = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
ALLOWED_QUALIFIERS = frozenset({"idle", "vision", "local_only", "no_cloud", "fast", "offline_ok"})

DEFAULT_OBJECTIVES_FULL = {
    "interactive": [],
    "quick_chat": [],
    "triage": [],
    "remediation": [],
    "pr_review": [],
    "evaluator": [],
    "advisor": [],
    "sdr_summary": [],
    "subagents": [],
    "clone_worker": [],
    "phytology": [],
    "vision": [],
}

LEGACY_OBJ_KEYS = (
    "interactive", "remediation", "pr_review", "evaluator", "advisor",
    "sdr_summary", "subagents", "clone_worker", "phytology", "quick_chat", "triage", "vision",
)


def _lodge_dir() -> Path:
    env = os.environ.get("LODGE_DIR", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2]


def george_dir() -> Path:
    env = os.environ.get("GEORGE_DIR", "").strip()
    if env:
        return Path(env)
    return _lodge_dir() / ".george"


def store_path() -> Path:
    return george_dir() / "endpoints.json"


def legacy_conf_path() -> Path:
    return george_dir() / "endpoints.conf"


def keys_conf_path() -> Path:
    return george_dir() / "keys.conf"


def _read_kv_conf(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            k, v = line.split("=", 1)
            k = k.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                continue
            v = v.strip()
            if v[:1] not in ("'", '"') and " #" in v:
                v = v.split(" #", 1)[0].strip()
            out[k] = v.strip("'\"")
    except OSError:
        pass
    return out


def local_node_id() -> str:
    env_n = (os.environ.get("LODGE_NODE_NAME") or "").strip().lower()
    if env_n and ID_RX.fullmatch(env_n):
        return env_n
    for cand in (george_dir() / "configs" / "lodge.conf", george_dir() / "lodge.conf"):
        kv = _read_kv_conf(cand)
        v = (kv.get("LODGE_NODE_NAME") or kv.get("SWARM_NODE_ID") or "").strip().lower()
        if v and v != "master" and ID_RX.fullmatch(v):
            return v
    try:
        h = re.sub(r"[^a-z0-9._-]+", "-", socket.gethostname().split(".")[0].lower()).strip("-._")
        return h[:48] or "lodge-node"
    except Exception:
        return "lodge-node"


def _atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def validate_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        raise ValueError("endpoint url is required")
    p = urllib.parse.urlsplit(u)
    if p.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme {p.scheme!r} (must be http or https)")
    if not p.hostname:
        raise ValueError("URL must include a hostname")
    if p.username or p.password:
        raise ValueError("URL must not embed credentials; use auth.secret_ref instead")
    if any(ch.isspace() or ord(ch) < 32 for ch in u):
        raise ValueError("URL contains control characters or whitespace")
    return u


def _infer_kind_from_url(url: str, remote_conf: dict[str, str]) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        host = (p.hostname or "").lower()
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        return "standalone_shared"
    tunnel_ports = set()
    for k in ("REMOTE_LOCAL_LLAMACPP_PORT", "REMOTE_LOCAL_OLLAMA_PORT"):
        if remote_conf.get(k, "").isdigit():
            tunnel_ports.add(int(remote_conf[k]))
    if host in ("127.0.0.1", "localhost", "::1", "george-inference") or host.endswith(".localhost") or host.endswith(".svc.cluster.local"):
        if port in tunnel_ports and remote_conf.get("REMOTE_SSH_TARGET"):
            return "standalone_shared"
        return "local_managed"
    if host.endswith(".local") or host.endswith(".lan") or host.endswith(".ts.net"):
        return "standalone_shared"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_link_local or ip.is_loopback:
            return "standalone_shared"
    except ValueError:
        pass
    return "cloud_api"


def _infer_provider(url: str, name: str = "") -> str:
    low = (url + " " + name).lower()
    if "openrouter.ai" in low:
        return "openrouter"
    if ":11434" in low or "ollama" in low:
        return "ollama"
    if "googleapis.com" in low or "api.openai.com" in low or "api.groq.com" in low or "api.together" in low:
        return "openai-compat"
    return "llama.cpp"


def _slugify(raw: str, fallback: str) -> str:
    s = re.sub(r"[^a-z0-9._:-]+", "-", (raw or "").strip().lower()).strip("-._:")
    if not s or not re.match(r"^[a-z0-9]", s):
        s = fallback
    return s[:64]


def _normalize_tls(tls_in: Any) -> dict[str, Any]:
    t = tls_in if isinstance(tls_in, dict) else {}
    out = {
        "enabled": bool(t.get("enabled", False)),
        "ca_file": str(t.get("ca_file") or "").strip(),
        "cert_file": str(t.get("cert_file") or "").strip(),
        "key_file": str(t.get("key_file") or "").strip(),
        "server_name": str(t.get("server_name") or "").strip(),
    }
    for k in ("ca_file", "cert_file", "key_file"):
        v = out[k]
        if v and (".." in v.split("/") or any(c.isspace() or ord(c) < 32 for c in v)):
            raise ValueError(f"invalid tls.{k} path")
    if out["cert_file"] or out["key_file"] or out["ca_file"]:
        out["enabled"] = True
    return out


def _normalize_endpoint(ep_id: str, raw: dict[str, Any], node_id: str) -> dict[str, Any]:
    if not ID_RX.fullmatch(ep_id):
        raise ValueError(f"invalid endpoint id: {ep_id!r}")
    url = validate_url(str(raw.get("url") or ""))
    adv = str(raw.get("advertise_url") or "").strip()
    if adv:
        adv = validate_url(adv)
    lodge_url = str(raw.get("lodge_web_url") or "").strip()
    if lodge_url:
        lodge_url = validate_url(lodge_url)

    kind = str(raw.get("kind") or "standalone_shared").strip().lower()
    if kind not in ENDPOINT_KINDS:
        raise ValueError(f"invalid endpoint kind {kind!r}; expected one of {ENDPOINT_KINDS}")

    provider = str(raw.get("provider") or _infer_provider(url, ep_id)).strip().lower()
    if provider not in PROVIDERS:
        provider = "openai-compat"

    auth_in = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    secret_ref = str(auth_in.get("secret_ref") or raw.get("auth_secret_ref") or "").strip()
    if secret_ref and not SECRET_REF_RX.fullmatch(secret_ref):
        raise ValueError(f"invalid auth.secret_ref {secret_ref!r} (expected UPPER_SNAKE_CASE key name)")
    auth_type = "bearer" if secret_ref else str(auth_in.get("type") or "none").strip().lower()
    if auth_type not in ("none", "bearer"):
        auth_type = "none"

    conc_in = raw.get("concurrency") if isinstance(raw.get("concurrency"), dict) else {}
    default_mode = "cloud_concurrent" if kind == "cloud_api" else "exclusive_1slot"
    c_mode = str(conc_in.get("mode") or default_mode).strip().lower()
    if c_mode not in CONCURRENCY_MODES:
        c_mode = default_mode
    default_slots = 4 if c_mode == "cloud_concurrent" else 1
    max_slots = max(1, min(64, int(conc_in.get("max_slots") or default_slots)))
    arbiter = str(conc_in.get("arbiter_node") or (node_id if kind in ("local_managed", "standalone_shared") else "")).strip().lower()
    if arbiter and not ID_RX.fullmatch(arbiter):
        arbiter = node_id

    tier_hint = raw.get("tier_hint")
    if tier_hint is not None and str(tier_hint).strip() != "":
        tier_hint = int(tier_hint)
        if tier_hint not in (0, 1, 2, 3):
            tier_hint = None
    else:
        tier_hint = None

    caps_in = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
    roles = raw.get("roles") or []
    if isinstance(roles, str):
        roles = [r.strip() for r in roles.split(",") if r.strip()]
    roles = [str(r).strip() for r in roles if str(r).strip()][:32]

    adapters_loaded = caps_in.get("loaded_adapters") or []
    if not isinstance(adapters_loaded, list):
        adapters_loaded = []

    tunnel_in = raw.get("tunnel")
    tunnel = None
    if isinstance(tunnel_in, dict) and (tunnel_in.get("ssh_target") or "").strip():
        st = str(tunnel_in.get("ssh_target") or "").strip()
        jh = str(tunnel_in.get("jump_host") or "").strip()
        if any(c in st + jh for c in ";|&$`\n\r"):
            raise ValueError("invalid characters in tunnel ssh_target/jump_host")
        tunnel = {
            "ssh_target": st,
            "jump_host": jh,
            "local_port": int(tunnel_in.get("local_port") or 18080),
            "remote_port": int(tunnel_in.get("remote_port") or 8080),
        }

    bench_in = raw.get("benchmark") if isinstance(raw.get("benchmark"), dict) else {}

    def _int_clamp(val: Any, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(val)))
        except (TypeError, ValueError):
            return default

    def _float_clamp(val: Any, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(val)))
        except (TypeError, ValueError):
            return default

    ctx_win = _int_clamp(raw.get("context_window") or raw.get("context"), 32768, 512, 2_097_152)
    return {
        "id": ep_id,
        "label": str(raw.get("label") or ep_id).strip()[:96],
        "kind": kind,
        "provider": provider,
        "url": url,
        "advertise_url": adv,
        "lodge_web_url": lodge_url,
        "share_with_swarm": bool(raw.get("share_with_swarm", kind == "local_managed")),
        "ephemeral": bool(raw.get("ephemeral", kind == "swarm_peer")),
        "peer_node": str(raw.get("peer_node") or "").strip().lower(),
        "standby": bool(raw.get("standby", False)),
        "tier_hint": tier_hint,
        "enabled": bool(raw.get("enabled", True)),
        "auth": {"type": auth_type, "secret_ref": secret_ref},
        "tls": _normalize_tls(raw.get("tls")),
        "concurrency": {
            "mode": c_mode,
            "max_slots": max_slots,
            "reserve_human_slot": bool(conc_in.get("reserve_human_slot", c_mode == "multi_slot" and max_slots >= 2)),
            "adaptive_header_pacing": bool(conc_in.get("adaptive_header_pacing", kind == "cloud_api")),
            "arbiter_node": arbiter,
            "lease_transport": str(conc_in.get("lease_transport") or ("http" if lodge_url else ("mqtt" if kind == "swarm_peer" else "auto"))).strip().lower(),
        },
        "model": str(raw.get("model") or "").strip()[:160],
        "context_window": ctx_win,
        "max_tokens": _int_clamp(raw.get("max_tokens"), int(ctx_win * 0.90), 256, 2_097_152),
        "compact_tokens": _int_clamp(raw.get("compact_tokens"), int(ctx_win * 0.78), 256, 2_097_152),
        "timeout": _int_clamp(raw.get("timeout"), 300 if kind == "cloud_api" else 900, 10, 3600),
        "temperature": _float_clamp(raw.get("temperature"), 0.7, 0.0, 2.0),
        "top_p": _float_clamp(raw.get("top_p"), 0.95, 0.05, 1.0),
        "hardware": str(raw.get("hardware") or "").strip()[:120],
        "roles": roles,
        "capabilities": {
            "vision": bool(caps_in.get("vision", "vision" in roles or "multimodal" in roles)),
            "tools": bool(caps_in.get("tools", True)),
            "reasoning": bool(caps_in.get("reasoning", False)),
            "params_b": caps_in.get("params_b"),
            "supports_lora_hotswap": bool(caps_in.get("supports_lora_hotswap", provider == "llama.cpp")),
            "loaded_adapters": [str(a)[:120] for a in adapters_loaded[:16]],
        },
        "tunnel": tunnel,
        "benchmark": {
            "ttft_ms": bench_in.get("ttft_ms"),
            "tok_per_sec": bench_in.get("tok_per_sec"),
            "tool_json_ok": bench_in.get("tool_json_ok"),
            "vision_ok": bench_in.get("vision_ok"),
            "tested_at": bench_in.get("tested_at"),
        },
    }


def _migrate_from_legacy_conf() -> dict[str, Any]:
    node_id = local_node_id()
    lodge_kv = _read_kv_conf(george_dir() / "configs" / "lodge.conf")
    if not lodge_kv:
        lodge_kv = _read_kv_conf(george_dir() / "lodge.conf")
    remote_kv = _read_kv_conf(george_dir() / "configs" / "remote.conf")
    if not remote_kv:
        remote_kv = _read_kv_conf(george_dir() / "remote.conf")

    conf_path = legacy_conf_path()
    if not conf_path.is_file():
        ex = _lodge_dir() / "endpoints.conf.example"
        conf_path = ex if ex.is_file() else conf_path
    ep_kv = _read_kv_conf(conf_path)

    # Detect node compute_class from lodge.conf hints
    compute_class = (os.environ.get("LODGE_COMPUTE_CLASS") or lodge_kv.get("LODGE_COMPUTE_CLASS") or "").strip().lower()
    if compute_class not in COMPUTE_CLASSES:
        prof = (lodge_kv.get("PROFILE_NAME") or "").lower()
        mob_mode = (lodge_kv.get("MOBILE_INFERENCE_MODE") or "").lower()
        if mob_mode == "hybrid":
            compute_class = "hybrid_edge"
        elif mob_mode in ("swarm", "cloud"):
            compute_class = "thin_client"
        elif "mobile" in prof:
            compute_class = "hybrid_edge"
        else:
            compute_class = "full_compute"

    endpoints: dict[str, Any] = {}
    tier_to_id: dict[str, str] = {}

    for t in (3, 1, 2, 0):
        url = ep_kv.get(f"TIER{t}_URL", "").strip()
        if not url:
            continue
        raw_name = ep_kv.get(f"TIER{t}_NAME", "").strip() or f"tier{t}"
        ep_id = _slugify(raw_name, f"tier{t}")
        if ep_id in endpoints:
            ep_id = f"{ep_id}-t{t}"
        kind = _infer_kind_from_url(url, remote_kv)
        prov = _infer_provider(url, raw_name)
        roles = [r.strip() for r in ep_kv.get(f"TIER{t}_ROLES", "").split(",") if r.strip()]
        enabled = ep_kv.get(f"TIER{t}_ENABLED", "1").lower() in ("1", "true", "yes", "on")
        tunnel = None
        if kind == "standalone_shared" and remote_kv.get("REMOTE_SSH_TARGET"):
            try:
                port = urllib.parse.urlsplit(url).port
            except ValueError:
                port = None
            if port and str(port) in (remote_kv.get("REMOTE_LOCAL_LLAMACPP_PORT", ""), remote_kv.get("REMOTE_LOCAL_OLLAMA_PORT", "")):
                tunnel = {
                    "ssh_target": remote_kv.get("REMOTE_SSH_TARGET", ""),
                    "jump_host": remote_kv.get("REMOTE_JUMP_HOST", ""),
                    "local_port": port,
                    "remote_port": 8080 if str(port) == remote_kv.get("REMOTE_LOCAL_LLAMACPP_PORT", "") else 11434,
                }
        try:
            endpoints[ep_id] = _normalize_endpoint(ep_id, {
                "label": raw_name,
                "kind": kind,
                "provider": prov,
                "url": url,
                "share_with_swarm": kind == "local_managed" and compute_class == "full_compute",
                "tier_hint": t,
                "enabled": enabled,
                "model": ep_kv.get(f"TIER{t}_MODEL", ""),
                "context_window": ep_kv.get(f"TIER{t}_CONTEXT", 32768),
                "max_tokens": ep_kv.get(f"TIER{t}_MAX_TOKENS", 24576),
                "compact_tokens": ep_kv.get(f"TIER{t}_COMPACT_TOKENS", 20000),
                "timeout": ep_kv.get(f"TIER{t}_TIMEOUT", 900),
                "temperature": ep_kv.get(f"TIER{t}_TEMPERATURE", 0.7),
                "top_p": ep_kv.get(f"TIER{t}_TOP_P", 0.95),
                "hardware": ep_kv.get(f"TIER{t}_HARDWARE", ""),
                "roles": roles,
                "tunnel": tunnel,
            }, node_id)
            tier_to_id[str(t)] = ep_id
        except ValueError:
            continue

    def _translate_cascade(spec: str) -> list[str]:
        out = []
        for raw_tok in (spec or "").split(","):
            tok = raw_tok.strip()
            if not tok:
                continue
            parts = tok.split(":")
            base = parts[0].strip()
            quals = [q.strip().lower() for q in parts[1:] if q.strip().lower() in ALLOWED_QUALIFIERS]
            mapped = tier_to_id.get(base, _slugify(base, base))
            if mapped in endpoints or mapped.startswith("peer:"):
                out.append(":".join([mapped] + quals) if quals else mapped)
        return out

    objectives = copy.deepcopy(DEFAULT_OBJECTIVES_FULL)
    for obj in LEGACY_OBJ_KEYS:
        val = ep_kv.get(f"OBJECTIVE_{obj.upper()}", "")
        if val:
            objectives[obj] = _translate_cascade(val)

    # Smart defaults for quick_chat/triage/vision if unset
    if not objectives["quick_chat"]:
        objectives["quick_chat"] = [tier_to_id[t] for t in ("2", "0", "1", "3") if t in tier_to_id][:2]
    if not objectives["triage"]:
        objectives["triage"] = list(objectives["quick_chat"])
    if not objectives["vision"]:
        vis = [f"{eid}:vision" for eid, e in endpoints.items() if e["enabled"] and e["capabilities"].get("vision")]
        objectives["vision"] = vis or ([tier_to_id["1"]] if "1" in tier_to_id else [])

    now = int(time.time())
    return {
        "schema_version": 2,
        "updated_at": now,
        "node_profile": {
            "node_id": node_id,
            "compute_class": compute_class,
            "swarm_role": "solo",
            "cluster_id": "lodge-main",
            "recruit_policy": "ask_operator",
            "game_mode_swarm_standby": True,
            "transport": "mqtt_tcp",
        },
        "endpoints": endpoints,
        "objectives": objectives,
        "session_pin": None,
        "active_experiment": "default",
        "experiments": {
            "default": {
                "label": "Default Migrated Routing",
                "objectives": copy.deepcopy(objectives),
                "created_at": now,
            }
        },
        "rollback_stack": [],
        "lock_roles": ep_kv.get("ENDPOINTS_LOCK_ROLES", "1") == "1",
    }


def load_store(*, auto_sync: bool = False) -> dict[str, Any]:
    p = store_path()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("schema_version") == 2 and isinstance(data.get("endpoints"), dict):
                data.setdefault("node_profile", {})
                data["node_profile"].setdefault("node_id", local_node_id())
                if data["node_profile"].get("compute_class") not in COMPUTE_CLASSES:
                    data["node_profile"]["compute_class"] = "full_compute"
                data["node_profile"].setdefault("recruit_policy", "ask_operator")
                data["node_profile"].setdefault("game_mode_swarm_standby", True)
                data.setdefault("objectives", copy.deepcopy(DEFAULT_OBJECTIVES_FULL))
                data.setdefault("experiments", {})
                data.setdefault("rollback_stack", [])
                data.setdefault("session_pin", None)
                return data
        except (OSError, ValueError):
            pass
    data = _migrate_from_legacy_conf()
    save_store(data, sync_legacy=auto_sync)
    return data


def _sh_quote(v: Any) -> str:
    s = str(v if v is not None else "").replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{s}"'


def sync_legacy_conf(data: dict[str, Any]) -> None:
    """Write-through sync of top 4 tier_hint endpoints + OBJECTIVE_* to .george/endpoints.conf."""
    eps = data.get("endpoints") or {}
    # Pick one best representative per legacy tier (3, 1, 2, 0)
    by_tier: dict[int, dict[str, Any]] = {}
    for e in eps.values():
        th = e.get("tier_hint")
        if th in (0, 1, 2, 3):
            if th not in by_tier or (e.get("enabled") and not by_tier[th].get("enabled")):
                by_tier[th] = e
    # Fill remaining legacy tiers from non-ephemeral enabled endpoints if slots open
    assigned_ids = {e["id"] for e in by_tier.values()}
    for t in (1, 2, 3, 0):
        if t in by_tier:
            continue
        for e in eps.values():
            if e["id"] not in assigned_ids and not e.get("ephemeral"):
                by_tier[t] = e
                assigned_ids.add(e["id"])
                break

    id_to_tier = {e["id"]: str(t) for t, e in by_tier.items()}
    lines = [
        "# Auto-synced from .george/endpoints.json (v2) — edit via Fabric Console or /endpoints.",
        f"# Node: {data.get('node_profile', {}).get('node_id', 'lodge')} ({data.get('node_profile', {}).get('compute_class', 'full_compute')})",
        "",
    ]
    for t in (3, 1, 2, 0):
        e = by_tier.get(t)
        if not e:
            continue
        lines.append(f"# ── Tier {t}: {e.get('label', e['id'])} ({e.get('kind')}) ──")
        lines.append(f"TIER{t}_NAME={_sh_quote(e['id'])}")
        lines.append(f"TIER{t}_URL={_sh_quote(e['url'])}")
        lines.append(f"TIER{t}_MODEL={_sh_quote(e.get('model', ''))}")
        lines.append(f"TIER{t}_CONTEXT={int(e.get('context_window') or 32768)}")
        lines.append(f"TIER{t}_ROLES={_sh_quote(','.join(e.get('roles') or []))}")
        lines.append(f"TIER{t}_ENABLED={1 if e.get('enabled') else 0}")
        lines.append(f"TIER{t}_MAX_TOKENS={int(e.get('max_tokens') or 24576)}")
        lines.append(f"TIER{t}_COMPACT_TOKENS={int(e.get('compact_tokens') or 20000)}")
        lines.append(f"TIER{t}_TIMEOUT={int(e.get('timeout') or 900)}")
        lines.append(f"TIER{t}_TEMPERATURE={float(e.get('temperature') or 0.7)}")
        lines.append(f"TIER{t}_TOP_P={float(e.get('top_p') or 0.95)}")
        if e.get("hardware"):
            lines.append(f"TIER{t}_HARDWARE={_sh_quote(e['hardware'])}")
        lines.append("")

    objs = data.get("objectives") or {}
    for obj_name in LEGACY_OBJ_KEYS:
        cascade = objs.get(obj_name) or []
        if not cascade:
            continue
        mapped = []
        for entry in cascade:
            parts = str(entry).split(":")
            # Preserve peer:<node>:<ep> prefix
            if parts[0] == "peer" and len(parts) >= 3:
                base = ":".join(parts[:3])
                quals = parts[3:]
            else:
                base = parts[0]
                quals = parts[1:]
            ref = id_to_tier.get(base, base)
            mapped.append(":".join([ref] + quals) if quals else ref)
        lines.append(f"OBJECTIVE_{obj_name.upper()}={_sh_quote(','.join(mapped))}")

    lines.append(f"ENDPOINTS_LOCK_ROLES={1 if data.get('lock_roles', True) else 0}")
    p = legacy_conf_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".endpoints.conf.", dir=str(p.parent))
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


@contextlib.contextmanager
def _file_lock(lock_name: str):
    lp = george_dir() / f".{lock_name}.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    with open(lp, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def save_store(data: dict[str, Any], *, sync_legacy: bool = True) -> None:
    data["schema_version"] = 2
    data["updated_at"] = int(time.time())
    _atomic_write_json(store_path(), data, mode=0o600)
    if sync_legacy:
        sync_legacy_conf(data)


def list_secret_refs() -> list[str]:
    """Return ONLY key names from .george/keys.conf (never values)."""
    kv = _read_kv_conf(keys_conf_path())
    return sorted(k for k in kv.keys() if SECRET_REF_RX.fullmatch(k))


def resolve_secret_value(secret_ref: str) -> str:
    """Server-side only: resolve a secret_ref from env or .george/keys.conf."""
    if not secret_ref or not SECRET_REF_RX.fullmatch(secret_ref):
        return ""
    v = (os.environ.get(secret_ref) or "").strip()
    if v:
        return v
    return (_read_kv_conf(keys_conf_path()).get(secret_ref) or "").strip()


def save_secret_ref(secret_ref: str, value: str) -> dict[str, Any]:
    """Write-only save of a secret to .george/keys.conf (0600, flock-protected). Never echoes value."""
    if not SECRET_REF_RX.fullmatch(secret_ref):
        raise ValueError(f"invalid secret key name: {secret_ref!r}")
    val = (value or "").strip()
    if not val or len(val) > 2048 or any(c in val for c in ("\n", "\r", "\0")):
        raise ValueError("invalid secret value")
    with _file_lock("keys"):
        p = keys_conf_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        if p.is_file():
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        found = False
        new_lines = []
        for ln in lines:
            if re.match(rf"^(?:export\s+)?{re.escape(secret_ref)}=", ln.strip()):
                new_lines.append(f"{secret_ref}={val}")
                found = True
            else:
                new_lines.append(ln)
        if not found:
            new_lines.append(f"{secret_ref}={val}")
        fd, tmp = tempfile.mkstemp(prefix=".keys.conf.", dir=str(p.parent))
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(new_lines) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return {"status": "ok", "secret_ref": secret_ref, "stored": True}


def upsert_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    with _file_lock("endpoints"):
        data = load_store()
        node_id = data["node_profile"]["node_id"]
        ep_id = str(payload.get("id") or "").strip().lower()
        if not ep_id:
            ep_id = _slugify(str(payload.get("label") or payload.get("name") or ""), f"ep-{int(time.time()) % 10000}")
        norm = _normalize_endpoint(ep_id, payload, node_id)
        data["endpoints"][ep_id] = norm
        save_store(data)
        return {"status": "ok", "endpoint": norm}


def delete_endpoint(ep_id: str) -> dict[str, Any]:
    if not ID_RX.fullmatch(ep_id):
        raise ValueError(f"invalid endpoint id: {ep_id!r}")
    with _file_lock("endpoints"):
        data = load_store()
        if ep_id not in data["endpoints"]:
            raise ValueError(f"endpoint {ep_id!r} not found")
        removed = data["endpoints"].pop(ep_id)
        for obj, casc in list(data.get("objectives", {}).items()):
            data["objectives"][obj] = [
                tok for tok in casc
                if _split_cascade_token(tok)[0] != ep_id
            ]
        if data.get("session_pin") == ep_id:
            data["session_pin"] = None
        save_store(data)
        return {"status": "ok", "deleted": ep_id, "kind": removed.get("kind")}


def _split_cascade_token(tok: str) -> tuple[str, set[str]]:
    parts = [p.strip() for p in str(tok).split(":") if p.strip()]
    if not parts:
        return "", set()
    # Handle peer:<node>:<ep_id>[:qual...]
    if parts[0] == "peer" and len(parts) >= 3:
        base = ":".join(parts[:3])
        quals = {q.lower() for q in parts[3:] if q.lower() in ALLOWED_QUALIFIERS}
        return base, quals
    base = parts[0]
    quals = {q.lower() for q in parts[1:] if q.lower() in ALLOWED_QUALIFIERS}
    return base, quals


def _endpoint_idle_from_local_state(ep_id: str) -> bool:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", ep_id)
    st_p = george_dir() / "ipc" / "inference_slots" / f"ep_{slug}" / "state.json"
    if not st_p.is_file():
        return True
    try:
        st = json.loads(st_p.read_text(encoding="utf-8"))
        if st.get("status") in ("STANDBY", "DRAINING", "BACKPRESSURE") or st.get("standby") or st.get("backpressure"):
            return False
        now = time.time()
        leases = st.get("active_leases") if isinstance(st.get("active_leases"), list) else (st.get("holders") or [])
        holders = [h for h in leases if float(h.get("expires_at") or 0) > now]
        return len(holders) < int(st.get("max_slots") or 1)
    except (OSError, ValueError):
        return True


def resolve_objective(objective: str, *, online_ids: set[str] | None = None,
                      idle_check: bool = True, ignore_pin: bool = False) -> dict[str, Any]:
    """Resolve an objective name to its winning endpoint respecting pin, standby, and qualifiers."""
    data = load_store()
    eps = data.get("endpoints") or {}
    obj = (objective or "interactive").strip().lower()

    # Check active session pin for interactive/chat turns
    pin = data.get("session_pin")
    if not ignore_pin and pin and obj in ("interactive", "quick_chat") and pin in eps:
        ep = eps[pin]
        if ep.get("enabled") and not ep.get("standby"):
            if online_ids is None or pin in online_ids:
                return {"status": "ok", "objective": obj, "endpoint_id": pin, "endpoint": ep, "reason": "session_pin"}

    # Tier alias lookup for legacy cascades ("1", "2", "3", "0")
    tier_map = {str(e["tier_hint"]): eid for eid, e in eps.items() if e.get("tier_hint") in (0, 1, 2, 3)}
    cascade = list((data.get("objectives") or {}).get(obj) or [])

    # Fallback cascade if objective has no explicit policy
    if not cascade:
        if obj in ("quick_chat", "triage"):
            # Hybrid edge prefers local_managed small model first; full_compute prefers fastest enabled
            cascade = [eid for eid, e in eps.items() if e.get("enabled") and e.get("kind") == "local_managed"]
        cascade += [eid for eid, e in eps.items() if e.get("enabled") and eid not in cascade]

    skipped: list[dict[str, str]] = []
    for raw_tok in cascade:
        base_raw, quals = _split_cascade_token(raw_tok)
        eid = tier_map.get(base_raw, base_raw)
        ep = eps.get(eid)
        if not ep:
            skipped.append({"token": raw_tok, "reason": "not_found"})
            continue
        if not ep.get("enabled"):
            skipped.append({"token": raw_tok, "reason": "disabled"})
            continue
        if ep.get("standby"):
            skipped.append({"token": raw_tok, "reason": "standby_game_mode"})
            continue
        if online_ids is not None and eid not in online_ids:
            skipped.append({"token": raw_tok, "reason": "offline"})
            continue
        if "vision" in quals and not (ep.get("capabilities") or {}).get("vision"):
            skipped.append({"token": raw_tok, "reason": "no_vision"})
            continue
        if "local_only" in quals and ep.get("kind") != "local_managed":
            skipped.append({"token": raw_tok, "reason": "not_local"})
            continue
        if "no_cloud" in quals and ep.get("kind") == "cloud_api":
            skipped.append({"token": raw_tok, "reason": "cloud_excluded"})
            continue
        if "idle" in quals and idle_check and not _endpoint_idle_from_local_state(eid):
            skipped.append({"token": raw_tok, "reason": "busy_spillover"})
            continue
        return {
            "status": "ok",
            "objective": obj,
            "endpoint_id": eid,
            "endpoint": ep,
            "matched_token": raw_tok,
            "skipped": skipped,
        }

    return {"status": "none", "objective": obj, "endpoint_id": None, "endpoint": None, "skipped": skipped}


def _push_rollback(data: dict[str, Any], reason: str) -> None:
    stack = data.setdefault("rollback_stack", [])
    stack.append({
        "at": int(time.time()),
        "reason": reason[:80],
        "active_experiment": data.get("active_experiment", "default"),
        "objectives": copy.deepcopy(data.get("objectives") or {}),
    })
    if len(stack) > 12:
        del stack[:-12]


def set_objectives(objectives_patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(objectives_patch, dict):
        raise ValueError("objectives must be a JSON object")
    with _file_lock("endpoints"):
        data = load_store()
        _push_rollback(data, "objectives_edit")
        for obj, raw_list in objectives_patch.items():
            k = str(obj).strip().lower()
            if not OBJ_RX.fullmatch(k):
                raise ValueError(f"invalid objective name: {obj!r}")
            if isinstance(raw_list, str):
                raw_list = [x.strip() for x in raw_list.split(",") if x.strip()]
            if not isinstance(raw_list, list):
                raise ValueError(f"cascade for {k!r} must be a list")
            clean = []
            for item in raw_list[:16]:
                base, quals = _split_cascade_token(str(item))
                if not base or not ID_RX.fullmatch(base):
                    raise ValueError(f"invalid endpoint token in {k!r}: {item!r}")
                clean.append(":".join([base] + sorted(quals)) if quals else base)
            data["objectives"][k] = clean
        save_store(data)
        return {"status": "ok", "objectives": data["objectives"]}


def set_node_profile(patch: dict[str, Any]) -> dict[str, Any]:
    with _file_lock("endpoints"):
        data = load_store()
        np = data["node_profile"]
        if "node_id" in patch and patch["node_id"]:
            nid = str(patch["node_id"]).strip().lower()
            if not ID_RX.fullmatch(nid):
                raise ValueError(f"invalid node_id: {nid!r}")
            np["node_id"] = nid
        if "compute_class" in patch and patch["compute_class"]:
            cc = str(patch["compute_class"]).strip().lower()
            if cc not in COMPUTE_CLASSES:
                raise ValueError(f"compute_class must be one of {COMPUTE_CLASSES}")
            np["compute_class"] = cc
        if "recruit_policy" in patch and patch["recruit_policy"]:
            rp = str(patch["recruit_policy"]).strip().lower()
            if rp not in RECRUIT_POLICIES:
                raise ValueError(f"recruit_policy must be one of {RECRUIT_POLICIES}")
            np["recruit_policy"] = rp
        if "cluster_id" in patch and patch["cluster_id"]:
            cid = str(patch["cluster_id"]).strip().lower()
            if not ID_RX.fullmatch(cid):
                raise ValueError(f"invalid cluster_id: {cid!r}")
            np["cluster_id"] = cid
        if "swarm_role" in patch and patch["swarm_role"]:
            sr = str(patch["swarm_role"]).strip().lower()
            if sr in ("solo", "host", "peer", "standby", "draining"):
                np["swarm_role"] = sr
        if "transport" in patch and patch["transport"]:
            tr = str(patch["transport"]).strip().lower()
            if tr in TRANSPORTS:
                np["transport"] = tr
        if "game_mode_swarm_standby" in patch:
            np["game_mode_swarm_standby"] = bool(patch["game_mode_swarm_standby"])
        save_store(data)
        return {"status": "ok", "node_profile": np}


def experiment_save(exp_id: str, label: str = "") -> dict[str, Any]:
    if not ID_RX.fullmatch(exp_id):
        raise ValueError(f"invalid experiment id: {exp_id!r}")
    with _file_lock("endpoints"):
        data = load_store()
        data["experiments"][exp_id] = {
            "label": (label or exp_id).strip()[:80],
            "objectives": copy.deepcopy(data.get("objectives") or {}),
            "created_at": int(time.time()),
        }
        data["active_experiment"] = exp_id
        save_store(data)
        return {"status": "ok", "experiment": exp_id, "experiments": data["experiments"]}


def experiment_activate(exp_id: str) -> dict[str, Any]:
    if not ID_RX.fullmatch(exp_id):
        raise ValueError(f"invalid experiment id: {exp_id!r}")
    with _file_lock("endpoints"):
        data = load_store()
        exp = data.get("experiments", {}).get(exp_id)
        if not exp:
            raise ValueError(f"experiment {exp_id!r} not found")
        _push_rollback(data, f"activate:{exp_id}")
        data["objectives"] = copy.deepcopy(exp.get("objectives") or {})
        data["active_experiment"] = exp_id
        save_store(data)
        return {"status": "ok", "active_experiment": exp_id, "objectives": data["objectives"]}


def experiment_rollback() -> dict[str, Any]:
    with _file_lock("endpoints"):
        data = load_store()
        stack = data.get("rollback_stack") or []
        if not stack:
            raise ValueError("no rollback snapshot available")
        prev = stack.pop()
        data["objectives"] = copy.deepcopy(prev.get("objectives") or {})
        data["active_experiment"] = prev.get("active_experiment") or "default"
        save_store(data)
        return {"status": "ok", "restored_from": prev.get("reason"), "active_experiment": data["active_experiment"], "objectives": data["objectives"]}


def set_pin(ep_id: str | None) -> dict[str, Any]:
    with _file_lock("endpoints"):
        data = load_store()
        if ep_id:
            if ep_id not in data["endpoints"]:
                raise ValueError(f"endpoint {ep_id!r} not found")
            data["session_pin"] = ep_id
        else:
            data["session_pin"] = None
        save_store(data, sync_legacy=False)
        return {"status": "ok", "session_pin": data["session_pin"]}


def peer_register_endpoints(peer_node: str, ep_specs: list[dict[str, Any]]) -> dict[str, Any]:
    """Register or refresh ephemeral swarm_peer endpoints advertised by a sibling node."""
    peer = (peer_node or "").strip().lower()
    if not ID_RX.fullmatch(peer):
        raise ValueError(f"invalid peer_node: {peer!r}")
    with _file_lock("endpoints"):
        data = load_store()
        prefix = f"peer:{peer}:"
        for old_id in [k for k in list(data["endpoints"].keys()) if k.startswith(prefix)]:
            data["endpoints"].pop(old_id, None)
        added = []
        for spec in (ep_specs or [])[:8]:
            raw_id = _slugify(str(spec.get("id") or "local"), "local")
            full_id = f"peer:{peer}:{raw_id}"[:64]
            if not spec.get("url"):
                continue
            try:
                norm = _normalize_endpoint(full_id, {
                    **spec,
                    "id": full_id,
                    "kind": "swarm_peer",
                    "ephemeral": True,
                    "peer_node": peer,
                    "share_with_swarm": False,
                    "enabled": True,
                    "concurrency": {
                        **(spec.get("concurrency") if isinstance(spec.get("concurrency"), dict) else {}),
                        "arbiter_node": peer,
                    },
                }, peer)
                data["endpoints"][full_id] = norm
                added.append(full_id)
            except ValueError:
                continue
        save_store(data, sync_legacy=False)
        return {"status": "ok", "peer_node": peer, "registered": added}


def peer_evict_endpoints(peer_node: str) -> dict[str, Any]:
    peer = (peer_node or "").strip().lower()
    if not ID_RX.fullmatch(peer):
        raise ValueError(f"invalid peer_node: {peer!r}")
    with _file_lock("endpoints"):
        data = load_store()
        prefix = f"peer:{peer}:"
        evicted = [k for k in list(data["endpoints"].keys()) if k.startswith(prefix)]
        for k in evicted:
            data["endpoints"].pop(k, None)
            if data.get("session_pin") == k:
                data["session_pin"] = None
        save_store(data, sync_legacy=False)
        return {"status": "ok", "peer_node": peer, "evicted": evicted}


def peer_set_standby(peer_node: str, standby: bool) -> dict[str, Any]:
    peer = (peer_node or "").strip().lower()
    with _file_lock("endpoints"):
        data = load_store()
        prefix = f"peer:{peer}:"
        updated = []
        for k, ep in data["endpoints"].items():
            if k.startswith(prefix) or (peer == data["node_profile"]["node_id"] and ep.get("kind") == "local_managed"):
                ep["standby"] = bool(standby)
                updated.append(k)
        save_store(data, sync_legacy=False)
        return {"status": "ok", "peer_node": peer, "standby": bool(standby), "updated": updated}


def apply_hybrid_edge_defaults(local_ep_id: str, remote_ep_id: str | None = None, cloud_ep_id: str | None = None) -> dict[str, Any]:
    """Configure recommended split-tier objectives for Class 2 hybrid_edge (e.g. Phone E2B + Remote Powerhouse)."""
    with _file_lock("endpoints"):
        data = load_store()
        heavy = [x for x in (f"{remote_ep_id}:idle" if remote_ep_id else None, cloud_ep_id, local_ep_id) if x]
        light = [x for x in (local_ep_id, f"{remote_ep_id}:idle" if remote_ep_id else None, cloud_ep_id) if x]
        data["node_profile"]["compute_class"] = "hybrid_edge"
        if local_ep_id in data["endpoints"]:
            data["endpoints"][local_ep_id]["share_with_swarm"] = False
        data["objectives"].update({
            "quick_chat": light,
            "triage": light,
            "evaluator": light,
            "sdr_summary": light,
            "interactive": heavy,
            "advisor": heavy,
            "remediation": heavy,
            "pr_review": heavy,
            "subagents": heavy,
            "clone_worker": heavy,
            "phytology": heavy,
            "vision": [f"{x.split(':')[0]}:vision" for x in heavy if x != local_ep_id] + [local_ep_id],
        })
        save_store(data)
        return {"status": "ok", "node_profile": data["node_profile"], "objectives": data["objectives"]}


def export_swarm_manifest() -> list[dict[str, Any]]:
    """Return ONLY share_with_swarm=true, non-standby, reachable-URL endpoints (NEVER secrets or localhost!)."""
    data = load_store()
    out = []
    for ep in data.get("endpoints", {}).values():
        if not ep.get("enabled") or not ep.get("share_with_swarm") or ep.get("standby") or ep.get("ephemeral"):
            continue
        adv = ep.get("advertise_url") or ep.get("url") or ""
        try:
            host = (urllib.parse.urlsplit(adv).hostname or "").lower()
        except ValueError:
            continue
        if host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            continue
        out.append({
            "id": ep["id"],
            "label": ep.get("label", ep["id"]),
            "provider": ep.get("provider", "llama.cpp"),
            "url": adv,
            "lodge_web_url": ep.get("lodge_web_url", ""),
            "model": ep.get("model", ""),
            "context_window": ep.get("context_window", 32768),
            "hardware": ep.get("hardware", ""),
            "roles": ep.get("roles", []),
            "capabilities": ep.get("capabilities", {}),
            "concurrency": {
                "mode": (ep.get("concurrency") or {}).get("mode", "exclusive_1slot"),
                "max_slots": (ep.get("concurrency") or {}).get("max_slots", 1),
                "arbiter_node": data["node_profile"]["node_id"],
            },
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Blue Lodge Named Endpoint Registry (v2)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    sub.add_parser("migrate")
    sub.add_parser("secret-refs")
    sub.add_parser("swarm-manifest")

    p_g = sub.add_parser("get"); p_g.add_argument("id")
    p_u = sub.add_parser("upsert"); p_u.add_argument("--json", default=None)
    p_d = sub.add_parser("delete"); p_d.add_argument("id")
    p_np = sub.add_parser("node-profile"); p_np.add_argument("--json", default=None)
    p_ss = sub.add_parser("save-secret"); p_ss.add_argument("key")
    p_ob = sub.add_parser("objectives"); p_ob.add_argument("--json", default=None)
    p_rs = sub.add_parser("resolve")
    p_rs.add_argument("objective")
    p_rs.add_argument("--online", default=None, help="comma-separated online endpoint ids")
    p_rs.add_argument("--no-idle-check", action="store_true")
    p_rs.add_argument("--ignore-pin", action="store_true")
    p_pin = sub.add_parser("pin"); p_pin.add_argument("id", nargs="?", default=None)
    p_es = sub.add_parser("exp-save"); p_es.add_argument("id"); p_es.add_argument("--label", default="")
    p_ea = sub.add_parser("exp-activate"); p_ea.add_argument("id")
    sub.add_parser("exp-rollback")
    p_pr = sub.add_parser("peer-register"); p_pr.add_argument("peer_node"); p_pr.add_argument("--json", default=None)
    p_pe = sub.add_parser("peer-evict"); p_pe.add_argument("peer_node")
    p_ps = sub.add_parser("peer-standby"); p_ps.add_argument("peer_node"); p_ps.add_argument("--on", action="store_true")
    p_he = sub.add_parser("hybrid-defaults")
    p_he.add_argument("--local", required=True)
    p_he.add_argument("--remote", default=None)
    p_he.add_argument("--cloud", default=None)

    a = ap.parse_args()
    try:
        if a.cmd == "show":
            res = load_store()
        elif a.cmd == "migrate":
            res = load_store(auto_sync=True)
        elif a.cmd == "secret-refs":
            res = {"status": "ok", "secret_refs": list_secret_refs()}
        elif a.cmd == "swarm-manifest":
            res = {"status": "ok", "endpoints": export_swarm_manifest()}
        elif a.cmd == "get":
            d = load_store()
            if a.id not in d["endpoints"]:
                raise ValueError(f"endpoint {a.id!r} not found")
            res = {"status": "ok", "endpoint": d["endpoints"][a.id]}
        elif a.cmd == "upsert":
            raw = a.json if a.json is not None else sys.stdin.read(1 << 16)
            res = upsert_endpoint(json.loads(raw or "{}"))
        elif a.cmd == "delete":
            res = delete_endpoint(a.id)
        elif a.cmd == "node-profile":
            raw = a.json if a.json is not None else sys.stdin.read(1 << 16)
            res = set_node_profile(json.loads(raw or "{}"))
        elif a.cmd == "save-secret":
            val = sys.stdin.readline().rstrip("\r\n")
            res = save_secret_ref(a.key, val)
        elif a.cmd == "objectives":
            raw = a.json if a.json is not None else sys.stdin.read(1 << 16)
            res = set_objectives(json.loads(raw or "{}"))
        elif a.cmd == "resolve":
            online = {x.strip() for x in a.online.split(",") if x.strip()} if a.online is not None else None
            res = resolve_objective(a.objective, online_ids=online, idle_check=not a.no_idle_check, ignore_pin=a.ignore_pin)
        elif a.cmd == "pin":
            res = set_pin(a.id)
        elif a.cmd == "exp-save":
            res = experiment_save(a.id, a.label)
        elif a.cmd == "exp-activate":
            res = experiment_activate(a.id)
        elif a.cmd == "exp-rollback":
            res = experiment_rollback()
        elif a.cmd == "peer-register":
            raw = a.json if a.json is not None else sys.stdin.read(1 << 16)
            res = peer_register_endpoints(a.peer_node, json.loads(raw or "[]"))
        elif a.cmd == "peer-evict":
            res = peer_evict_endpoints(a.peer_node)
        elif a.cmd == "peer-standby":
            res = peer_set_standby(a.peer_node, a.on)
        elif a.cmd == "hybrid-defaults":
            res = apply_hybrid_edge_defaults(a.local, a.remote, a.cloud)
        else:
            raise ValueError(f"unknown cmd {a.cmd}")
        print(json.dumps(res, indent=2))
        return 0
    except Exception as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
