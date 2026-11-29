#!/usr/bin/env python3
"""Blue Lodge Sovereign Swarm — Active Idle Peer Offload & Cross-Agent Capability Graph (Phase 4).

Provides FIFO-IPC-native, capability-matched idle peer offload and standing work-stealing across
the Sovereign Swarm while preserving strict node sovereignty:

1. Cross-Agent Capability Manifest & Live `willing_to_help` State:
   - Combines static host tool/module capabilities (from `ecotype_probe`) with live FIFO IPC
     endpoint state (`lease_manager.get_all_statuses()`), idle dwell, human presence, and daily
     helper thermal/usage quotas.
   - Advertises ONLY enabled module IDs and tool booleans (zero private secrets/configs).
2. Sovereignty Guard:
   - Hard-blocks node-bound domains (`sdr`, `lan_security`, `capital_execution`, `local_discord`,
     `smart_home_cast`) from ever being offloaded across nodes.
3. Capability-Matched Offload (`run_offload_task`) with Transparent Local Fallback:
   - Scores online peers advertising `willing_to_help=True`, `gpu_status=IDLE`, zero FIFO waiters,
     matching `workload_class` and `require_caps`, and remaining helper quota.
   - Dispatches via `delivery_mode="backchannel"` (origin-owned Discord delivery + local artifact
     `.george/runs/swarm_task_<id>/final_reply.md`).
   - Returns `fallback_local=True` cleanly whenever no helper is idle or a helper yields/fails.
4. Standing Idle Work-Stealing Queue (`offload_queue.json`):
   - Background sweep dispatches at most 1 queued item per idle helper over `failback` (P35) so
     peer humans always preempt instantaneously.

Stdlib only (100% Termux, container, SBC, and workstation compatible).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Callable

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(LODGE_DIR / "lib" / "agents"))
sys.path.insert(0, str(LODGE_DIR / "lib" / "core"))

import swarm_protocol  # noqa: E402

VALID_OFFLOAD_CLASSES = (
    "web_research",
    "code_review",
    "summarization",
    "doc_analysis",
    "backtest_sim",
    "vision_analysis",
)
VALID_EXEC_CLASSES = ("serial_wait", "failback")
CAP_TAG_RE = re.compile(r"^[a-z0-9_.-]{2,48}$")
NODE_BOUND_DOMAINS = frozenset({
    "sdr",
    "lan_security",
    "the-tyler",
    "tyler",
    "capital_execution",
    "crypto_execute",
    "local_discord",
    "smart_home_cast",
    "cast",
})

DEFAULT_OFFLOAD_CONFIG: dict[str, Any] = {
    "offload_enabled": True,
    "idle_helper_enabled": True,
    "cron_offload_enabled": True,
    "prefer_local_when_idle": False,
    "allowed_helper_classes": [
        "web_research",
        "code_review",
        "summarization",
        "doc_analysis",
        "backtest_sim",
        "vision_analysis",
    ],
    "min_idle_sec_to_help": 180,
    "max_helper_tasks_per_day": 12,
    "max_offloads_per_day": 12,
    "default_execution_class": "serial_wait",
    "offload_priority": 40,
    "offload_timeout_sec": 900,
    "max_peer_rtt_ms": 5000,
}


# ── Storage Paths ────────────────────────────────────────────────────────────

def _swarm_dir() -> Path:
    d = swarm_protocol._swarm_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return _swarm_dir() / "offload_config.json"


def _usage_path() -> Path:
    return _swarm_dir() / "offload_usage.json"


def _queue_path() -> Path:
    return _swarm_dir() / "offload_queue.json"


# ── Config Validation ────────────────────────────────────────────────────────

def _parse_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _validate_offload_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_OFFLOAD_CONFIG)
    cfg["allowed_helper_classes"] = list(DEFAULT_OFFLOAD_CONFIG["allowed_helper_classes"])
    if not isinstance(raw, dict):
        return cfg
    for bk in ("offload_enabled", "idle_helper_enabled", "cron_offload_enabled", "prefer_local_when_idle"):
        if bk in raw:
            cfg[bk] = _parse_bool(raw[bk])
    if "allowed_helper_classes" in raw:
        val = raw["allowed_helper_classes"]
        if isinstance(val, str):
            val = [x.strip().lower() for x in val.split(",") if x.strip()]
        if isinstance(val, list):
            clean = [str(x).strip().lower() for x in val if str(x).strip().lower() in VALID_OFFLOAD_CLASSES]
            cfg["allowed_helper_classes"] = sorted(set(clean))
    ec = str(raw.get("default_execution_class") or cfg["default_execution_class"]).strip().lower()
    if ec in VALID_EXEC_CLASSES:
        cfg["default_execution_class"] = ec
    bounds = {
        "min_idle_sec_to_help": (30, 7200),
        "max_helper_tasks_per_day": (0, 100),
        "max_offloads_per_day": (0, 100),
        "offload_priority": (20, 65),
        "offload_timeout_sec": (120, 2400),
        "max_peer_rtt_ms": (200, 30000),
    }
    for k, (lo, hi) in bounds.items():
        if k in raw:
            try:
                cfg[k] = max(lo, min(hi, int(raw[k])))
            except (TypeError, ValueError):
                pass
    return cfg


def load_offload_config() -> dict[str, Any]:
    return _validate_offload_config(swarm_protocol._read_json(_config_path(), {}))


def update_offload_config(patch: dict[str, Any]) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        cur = swarm_protocol._read_json(_config_path(), {})
        merged = dict(DEFAULT_OFFLOAD_CONFIG)
        if isinstance(cur, dict):
            merged.update(cur)
        for k, v in (patch or {}).items():
            if k in DEFAULT_OFFLOAD_CONFIG:
                merged[k] = v
        clean = _validate_offload_config(merged)
        swarm_protocol._atomic_write_json(_config_path(), clean)
        return clean

    return swarm_protocol._with_lock("offload_config", _op)


# ── Daily Usage & Quotas ─────────────────────────────────────────────────────

def _read_usage(now_ts: int | None = None) -> dict[str, Any]:
    ts = int(time.time()) if now_ts is None else int(now_ts)
    doc = swarm_protocol._read_json(_usage_path(), {"helped": [], "offloaded": [], "history": []})
    if not isinstance(doc, dict):
        doc = {"helped": [], "offloaded": [], "history": []}
    helped = [r for r in (doc.get("helped") or []) if ts - int(r.get("ts") or 0) < 86400]
    offloaded = [r for r in (doc.get("offloaded") or []) if ts - int(r.get("ts") or 0) < 86400]
    return {
        "helped_24h": len(helped),
        "offloaded_24h": len(offloaded),
        "helped": helped,
        "offloaded": offloaded,
        "history": list(doc.get("history") or [])[:40],
    }


def record_helper_execution(task_id: str, from_peer: str, workload_class: str, *, ok: bool = True) -> None:
    now_ts = int(time.time())

    def _op() -> None:
        doc = swarm_protocol._read_json(_usage_path(), {"helped": [], "offloaded": [], "history": []})
        helped = [r for r in (doc.get("helped") or []) if now_ts - int(r.get("ts") or 0) < 86400 * 2]
        entry = {"ts": now_ts, "direction": "helped", "task_id": task_id, "peer": from_peer, "workload_class": workload_class, "ok": ok}
        helped.append(entry)
        hist = list(doc.get("history") or [])
        hist.insert(0, entry)
        doc["helped"] = helped[-120:]
        doc["history"] = hist[:60]
        swarm_protocol._atomic_write_json(_usage_path(), doc)

    swarm_protocol._with_lock("offload_usage", _op)


def record_offload_dispatch(
    task_id: str,
    to_peer: str,
    workload_class: str,
    *,
    ok: bool = True,
    artifact_path: str = "",
    elapsed_ms: int = 0,
    status: str = "completed",
) -> None:
    now_ts = int(time.time())

    def _op() -> None:
        doc = swarm_protocol._read_json(_usage_path(), {"helped": [], "offloaded": [], "history": []})
        offloaded = [r for r in (doc.get("offloaded") or []) if now_ts - int(r.get("ts") or 0) < 86400 * 2]
        entry = {
            "ts": now_ts,
            "direction": "offloaded",
            "task_id": task_id,
            "peer": to_peer,
            "workload_class": workload_class,
            "ok": ok,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "artifact_path": artifact_path,
        }
        offloaded.append(entry)
        hist = list(doc.get("history") or [])
        hist.insert(0, entry)
        doc["offloaded"] = offloaded[-120:]
        doc["history"] = hist[:60]
        swarm_protocol._atomic_write_json(_usage_path(), doc)

    swarm_protocol._with_lock("offload_usage", _op)


# ── Live FIFO IPC & Helper Willingness Snapshot ──────────────────────────────

def _read_local_fifo_snapshot(now_ts: int | None = None) -> dict[str, Any]:
    ts = int(time.time()) if now_ts is None else int(now_ts)
    try:
        sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
        import lease_manager  # noqa: E402
        st_all = lease_manager.get_all_statuses(now=ts)
        eps = st_all.get("endpoints") or []
        if not eps:
            return {
                "gpu_status": "IDLE",
                "active_leases_count": 0,
                "waiters_count": 0,
                "gpu_idle_sec": 3600,
                "endpoint_count": 0,
            }
        worst_status = "IDLE"
        sev_order = {"IDLE": 0, "ACTIVE": 1, "BACKPRESSURE": 2, "DRAINING": 3, "STANDBY": 4}
        total_active = 0
        total_waiters = 0
        latest_busy_ts = 0
        for ep in eps:
            st_s = str(ep.get("status") or "IDLE").upper()
            if sev_order.get(st_s, 1) > sev_order.get(worst_status, 0):
                worst_status = st_s
            total_active += len(ep.get("active_leases") or [])
            total_waiters += len(ep.get("waiters") or [])
            granted = int((ep.get("stats") or {}).get("granted") or 0)
            if granted > 0:
                latest_busy_ts = max(latest_busy_ts, int(ep.get("updated_at") or 0))
        if worst_status != "IDLE" or total_active > 0 or total_waiters > 0:
            idle_sec = 0
        elif latest_busy_ts <= 0:
            idle_sec = 3600
        else:
            idle_sec = max(0, ts - latest_busy_ts)
        return {
            "gpu_status": worst_status,
            "active_leases_count": total_active,
            "waiters_count": total_waiters,
            "gpu_idle_sec": idle_sec,
            "endpoint_count": len(eps),
        }
    except Exception:
        return {
            "gpu_status": "IDLE",
            "active_leases_count": 0,
            "waiters_count": 0,
            "gpu_idle_sec": 3600,
            "endpoint_count": 0,
        }


def collect_live_fifo_and_helper_state(
    *,
    structured_caps: dict[str, Any] | None = None,
    role_state: str = "online",
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Compute live FIFO IPC pressure + `willing_to_help` status for heartbeat publication."""
    ts = int(time.time()) if now_ts is None else int(now_ts)
    cfg = load_offload_config()
    usage = _read_usage(ts)
    fifo = _read_local_fifo_snapshot(ts)

    if structured_caps is None:
        try:
            import ecotype_probe  # noqa: E402
            structured_caps = ecotype_probe.compute_structured_capabilities()
        except Exception:
            structured_caps = {"tools": ["swarm", "dialogue"], "modules": [], "capable_offload_classes": ["summarization"], "node_bound": list(NODE_BOUND_DOMAINS)}

    capable = set(structured_caps.get("capable_offload_classes") or [])
    allowed = set(cfg.get("allowed_helper_classes") or [])
    offloadable_classes = sorted(capable & allowed) if cfg.get("idle_helper_enabled", True) else []

    cap_day = int(cfg.get("max_helper_tasks_per_day", 12))
    helped_24h = int(usage.get("helped_24h", 0))
    quota_rem = max(0, cap_day - helped_24h)

    human_active = False
    try:
        import swarm_dialogue  # noqa: E402
        human_active, _ = swarm_dialogue.is_local_human_active()
    except Exception:
        human_active = False

    min_idle = int(cfg.get("min_idle_sec_to_help", 180))
    willing = False
    block_reason = ""
    if not cfg.get("idle_helper_enabled", True):
        block_reason = "idle_helper_disabled"
    elif role_state != "online":
        block_reason = f"role_{role_state}"
    elif human_active:
        block_reason = "local_human_active"
    elif fifo["gpu_status"] != "IDLE":
        block_reason = f"fifo_{fifo['gpu_status'].lower()}"
    elif fifo["active_leases_count"] > 0 or fifo["waiters_count"] > 0:
        block_reason = f"fifo_busy(active={fifo['active_leases_count']},waiters={fifo['waiters_count']})"
    elif fifo["gpu_idle_sec"] < min_idle:
        block_reason = f"idle_dwell_waiting({fifo['gpu_idle_sec']}s/{min_idle}s)"
    elif quota_rem <= 0:
        block_reason = f"helper_daily_quota_exhausted({helped_24h}/{cap_day})"
    elif not offloadable_classes:
        block_reason = "no_allowed_helper_classes"
    else:
        willing = True

    return {
        "fifo_status": fifo,
        "helper_status": {
            "idle_helper_enabled": bool(cfg.get("idle_helper_enabled", True)),
            "willing_to_help": willing,
            "reason": "ready" if willing else block_reason,
            "offloadable_classes": offloadable_classes,
            "helper_tasks_24h": helped_24h,
            "max_helper_tasks_per_day": cap_day,
            "helper_quota_remaining": quota_rem,
        },
    }


def check_inbound_helper_policy(workload_class: str) -> tuple[bool, str]:
    """Validate an inbound idle-offload request on the executing helper node."""
    cfg = load_offload_config()
    if not cfg.get("idle_helper_enabled", True):
        return False, "helper_disabled_by_operator"
    wc = (workload_class or "").strip().lower()
    if wc in NODE_BOUND_DOMAINS:
        return False, f"node_bound_domain_rejected:{wc}"
    if wc and wc not in set(cfg.get("allowed_helper_classes") or []):
        return False, f"helper_class_not_allowed:{wc}"
    usage = _read_usage()
    cap_day = int(cfg.get("max_helper_tasks_per_day", 12))
    if usage["helped_24h"] >= cap_day:
        return False, f"helper_daily_quota_exhausted:{usage['helped_24h']}/{cap_day}"
    return True, "ok"


# ── Sovereignty & Capability-Matched Peer Selection ──────────────────────────

def validate_offload_request(workload_class: str, require_caps: list[str] | None = None) -> tuple[bool, str, str, list[str]]:
    """Validate workload_class & required capability tags against sovereignty & allowlist rules."""
    wc = (workload_class or "web_research").strip().lower()
    if wc in NODE_BOUND_DOMAINS:
        return False, f"node_bound_domain_cannot_offload:{wc}", wc, []
    if wc not in VALID_OFFLOAD_CLASSES:
        return False, f"invalid_workload_class:{wc}", wc, []
    clean_caps: list[str] = []
    for c in (require_caps or []):
        ct = str(c).strip().lower()
        if not ct:
            continue
        if ct in NODE_BOUND_DOMAINS:
            return False, f"node_bound_capability_cannot_offload:{ct}", wc, []
        if not CAP_TAG_RE.fullmatch(ct):
            return False, f"invalid_capability_tag:{ct}", wc, []
        if ct not in clean_caps:
            clean_caps.append(ct)
    return True, "ok", wc, clean_caps


def select_capable_idle_peer(
    workload_class: str,
    require_caps: list[str] | None = None,
    *,
    peers_summary: dict[str, Any] | None = None,
    cfg: dict[str, Any] | None = None,
    prefer_peer: str = "",
) -> dict[str, Any]:
    """Select the best online, idle, capability-matched helper peer (FIFO + sovereignty aware)."""
    ok_v, v_err, wc, caps = validate_offload_request(workload_class, require_caps)
    if not ok_v:
        return {"ok": False, "selected_peer": None, "reason": v_err, "candidates": []}

    c = cfg or load_offload_config()
    if peers_summary is None:
        import swarm_daemon  # noqa: E402
        peers_summary = swarm_daemon.summarize_peers_and_recommendations()

    self_node = swarm_protocol._local_node_id()
    max_rtt = int(c.get("max_peer_rtt_ms", 5000))
    scored: list[tuple[float, dict[str, Any]]] = []
    diagnostics: list[dict[str, Any]] = []

    for p in (peers_summary.get("peers") or []):
        nid = str(p.get("node_id") or "").strip()
        if not nid or nid.lower() == self_node.lower():
            continue
        if prefer_peer and prefer_peer.lower() != "auto" and nid.lower() != prefer_peer.lower():
            continue
        ct = p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {}
        sc = ct.get("structured_capabilities") if isinstance(ct.get("structured_capabilities"), dict) else {}
        fifo = ct.get("fifo_status") if isinstance(ct.get("fifo_status"), dict) else (p.get("fifo_status") if isinstance(p.get("fifo_status"), dict) else {})
        hs = ct.get("helper_status") if isinstance(ct.get("helper_status"), dict) else (p.get("helper_status") if isinstance(p.get("helper_status"), dict) else {})

        peer_tools = set(sc.get("tools") or ct.get("capabilities") or [])
        peer_classes = set(hs.get("offloadable_classes") or sc.get("capable_offload_classes") or [])
        gpu_st = str(fifo.get("gpu_status") or "IDLE").upper()
        waiters = int(fifo.get("waiters_count") or 0)
        active_cnt = int(p.get("active_tasks_count") or 0)
        rtt = p.get("ewma_rtt_ms")
        willing = hs.get("willing_to_help")
        quota_rem = int(hs.get("helper_quota_remaining") if hs.get("helper_quota_remaining") is not None else 1)

        rej = ""
        if str(p.get("state") or "").lower() != "online":
            rej = f"state_{p.get('state')}"
        elif willing is False:
            rej = f"not_willing:{hs.get('reason') or 'busy'}"
        elif willing is None and (active_cnt > 0 or gpu_st != "IDLE"):
            rej = f"legacy_peer_busy(active={active_cnt},gpu={gpu_st})"
        elif gpu_st != "IDLE":
            rej = f"fifo_{gpu_st.lower()}"
        elif waiters > 0 or active_cnt > 0:
            rej = f"peer_busy(active={active_cnt},waiters={waiters})"
        elif quota_rem <= 0:
            rej = "helper_quota_exhausted"
        elif peer_classes and wc not in peer_classes:
            rej = f"class_not_offered:{wc}"
        elif caps and not all(req in peer_tools for req in caps):
            missing = [req for req in caps if req not in peer_tools]
            rej = f"missing_caps:{','.join(missing)}"
        elif rtt is not None and float(rtt) > max_rtt:
            rej = f"rtt_too_high:{int(rtt)}ms>{max_rtt}ms"

        if rej:
            diagnostics.append({"node_id": nid, "eligible": False, "reason": rej})
            continue

        tps = float(ct.get("tok_per_sec") or ct.get("estimated_tok_per_sec") or 12.0)
        idle_s = float(fifo.get("gpu_idle_sec") or 300.0)
        rtt_ms = float(rtt if rtt is not None else 500.0)
        speed_norm = min(1.0, tps / 40.0)
        idle_norm = min(1.0, idle_s / 1800.0)
        rtt_bonus = max(0.0, 1.0 - (rtt_ms / max(500.0, float(max_rtt))))
        quota_norm = min(1.0, quota_rem / 12.0)
        score = round(speed_norm * 0.45 + idle_norm * 0.25 + rtt_bonus * 0.20 + quota_norm * 0.10, 4)
        cand = {
            "node_id": nid,
            "eligible": True,
            "score": score,
            "tok_per_sec": tps,
            "rtt_ms": rtt,
            "gpu_idle_sec": int(idle_s),
            "helper_quota_remaining": quota_rem,
            "offloadable_classes": sorted(peer_classes),
        }
        diagnostics.append(cand)
        scored.append((score, cand))

    if not scored:
        return {
            "ok": True,
            "selected_peer": None,
            "reason": "no_capable_idle_peer",
            "workload_class": wc,
            "require_caps": caps,
            "candidates": diagnostics,
        }
    scored.sort(key=lambda kv: (-kv[0], kv[1]["node_id"].lower()))
    best = scored[0][1]
    return {
        "ok": True,
        "selected_peer": best["node_id"],
        "selected_meta": best,
        "reason": "selected",
        "workload_class": wc,
        "require_caps": caps,
        "candidates": diagnostics,
    }


# ── Synchronous Capability-Matched Offload (With Transparent Local Fallback) ─

def run_offload_task(
    *,
    objective: str,
    workload_class: str = "web_research",
    require_caps: list[str] | None = None,
    origin_reply_channel: str = "",
    output_path: str = "",
    execution_class: str = "",
    timeout_sec: int = 0,
    prefer_peer: str = "auto",
    is_cron: bool = False,
    peers_summary: dict[str, Any] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attempt to offload a stateless task to an idle capable peer; signal `fallback_local=True` on any miss."""
    clean_obj = (objective or "").strip()
    if not clean_obj:
        return {"ok": False, "fallback_local": False, "error": "empty_objective"}
    ok_v, v_err, wc, caps = validate_offload_request(workload_class, require_caps)
    if not ok_v:
        return {"ok": False, "fallback_local": True, "reason": v_err}

    cfg = load_offload_config()
    if not cfg.get("offload_enabled", True):
        return {"ok": False, "fallback_local": True, "reason": "offload_disabled"}
    if is_cron and not cfg.get("cron_offload_enabled", True):
        return {"ok": False, "fallback_local": True, "reason": "cron_offload_disabled"}

    usage = _read_usage()
    max_off = int(cfg.get("max_offloads_per_day", 12))
    if usage["offloaded_24h"] >= max_off:
        return {"ok": False, "fallback_local": True, "reason": f"offload_daily_quota_exhausted:{usage['offloaded_24h']}/{max_off}"}

    if cfg.get("prefer_local_when_idle", False):
        local_fifo = _read_local_fifo_snapshot()
        if local_fifo["gpu_status"] == "IDLE" and local_fifo["active_leases_count"] == 0 and local_fifo["waiters_count"] == 0:
            return {"ok": False, "fallback_local": True, "reason": "prefer_local_when_idle"}

    sel = select_capable_idle_peer(wc, caps, peers_summary=peers_summary, cfg=cfg, prefer_peer=prefer_peer)
    peer = sel.get("selected_peer")
    if not peer:
        return {"ok": False, "fallback_local": True, "reason": sel.get("reason", "no_capable_idle_peer"), "candidates": sel.get("candidates") or []}

    ec = execution_class.strip().lower() if execution_class else str(cfg.get("default_execution_class") or "serial_wait")
    if ec not in VALID_EXEC_CLASSES:
        ec = "serial_wait"
    to_s = int(timeout_sec) if timeout_sec and int(timeout_sec) > 0 else int(cfg.get("offload_timeout_sec", 900))
    prio = int(cfg.get("offload_priority", 40))

    if dispatch_fn is None:
        import swarm_daemon  # noqa: E402
        dispatch_fn = swarm_daemon.dispatch_react_task

    res = dispatch_fn(
        objective=clean_obj,
        peer=peer,
        reply_channel=origin_reply_channel,
        delivery_mode="backchannel",
        priority=prio,
        timeout_sec=to_s,
        execution_class=ec,
        workload_class=wc,
        is_idle_offload=True,
        wait_for_completion=True,
    )
    tid = str(res.get("task_id") or "")
    out_txt = str(res.get("output") or "").strip()
    art_path = str(res.get("artifact_path") or "")
    st_res = str(res.get("status") or ("completed" if res.get("ok") else "failed"))

    if not res.get("ok") or not out_txt:
        record_offload_dispatch(tid or "none", peer, wc, ok=False, status=st_res, elapsed_ms=int(res.get("elapsed_ms") or 0))
        return {
            "ok": False,
            "fallback_local": True,
            "peer": peer,
            "task_id": tid,
            "status": st_res,
            "reason": str(res.get("error") or st_res or "peer_offload_failed"),
        }

    if output_path:
        op = Path(output_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        tmp = op.with_suffix(op.suffix + ".tmp")
        tmp.write_text(out_txt + "\n", encoding="utf-8")
        os.replace(tmp, op)

    record_offload_dispatch(
        tid,
        peer,
        wc,
        ok=True,
        artifact_path=art_path or output_path,
        elapsed_ms=int(res.get("elapsed_ms") or 0),
        status="completed",
    )
    return {
        "ok": True,
        "fallback_local": False,
        "executed_by": peer,
        "task_id": tid,
        "workload_class": wc,
        "execution_class": ec,
        "elapsed_ms": res.get("elapsed_ms"),
        "artifact_path": art_path,
        "output_path": output_path,
        "discord_posted": bool(res.get("discord_posted", False)),
        "output": out_txt,
    }


# ── Standing Idle Work-Stealing Backlog ──────────────────────────────────────

def _load_queue_doc() -> dict[str, Any]:
    doc = swarm_protocol._read_json(_queue_path(), {"pending": [], "in_flight": {}, "completed": []})
    if not isinstance(doc, dict):
        doc = {"pending": [], "in_flight": {}, "completed": []}
    doc.setdefault("pending", [])
    doc.setdefault("in_flight", {})
    doc.setdefault("completed", [])
    return doc


def enqueue_offload_item(
    *,
    objective: str,
    workload_class: str = "web_research",
    require_caps: list[str] | None = None,
    origin_reply_channel: str = "",
    output_path: str = "",
    priority: int = 35,
    execution_class: str = "failback",
) -> dict[str, Any]:
    """Add a stateless background job to the idle work-stealing backlog (bounded 32, deduped)."""
    clean_obj = (objective or "").strip()[:2400]
    if not clean_obj:
        return {"ok": False, "error": "empty_objective"}
    ok_v, v_err, wc, caps = validate_offload_request(workload_class, require_caps)
    if not ok_v:
        return {"ok": False, "error": v_err}
    ec = execution_class if execution_class in VALID_EXEC_CLASSES else "failback"
    fp = hashlib.sha256(f"{wc}|{','.join(sorted(caps))}|{clean_obj[:200]}".encode("utf-8")).hexdigest()[:16]
    now_ts = int(time.time())
    item_id = f"ofl_{now_ts}_{secrets.token_hex(4)}"

    def _op() -> dict[str, Any]:
        doc = _load_queue_doc()
        pending = list(doc.get("pending") or [])
        if any(x.get("fingerprint") == fp for x in pending):
            return {"ok": True, "deduped": True, "fingerprint": fp, "queue_depth": len(pending)}
        item = {
            "item_id": item_id,
            "fingerprint": fp,
            "objective": clean_obj,
            "workload_class": wc,
            "require_caps": caps,
            "origin_reply_channel": origin_reply_channel.strip(),
            "output_path": output_path.strip(),
            "priority": max(20, min(65, int(priority))),
            "execution_class": ec,
            "retries": 0,
            "created_at": now_ts,
            "status": "pending",
        }
        pending.append(item)
        doc["pending"] = pending[-32:]
        swarm_protocol._atomic_write_json(_queue_path(), doc)
        return {"ok": True, "deduped": False, "item": item, "queue_depth": len(doc["pending"])}

    return swarm_protocol._with_lock("offload_queue", _op)


def sweep_idle_offload_queue(
    *,
    peers_summary: dict[str, Any] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Steal at most 1 queued backlog item per willing idle helper peer (respects FIFO & daily caps)."""
    cfg = load_offload_config()
    if not cfg.get("offload_enabled", True):
        return {"ok": True, "skipped": True, "reason": "offload_disabled", "dispatched": 0}
    usage = _read_usage()
    if usage["offloaded_24h"] >= int(cfg.get("max_offloads_per_day", 12)):
        return {"ok": True, "skipped": True, "reason": "offload_daily_quota_exhausted", "dispatched": 0}

    doc = _load_queue_doc()
    if not doc.get("pending"):
        return {"ok": True, "dispatched": 0, "reason": "queue_empty"}

    if peers_summary is None:
        import swarm_daemon  # noqa: E402
        peers_summary = swarm_daemon.summarize_peers_and_recommendations()
    if dispatch_fn is None:
        import swarm_daemon  # noqa: E402
        dispatch_fn = swarm_daemon.dispatch_react_task

    dispatched: list[dict[str, Any]] = []
    used_peers: set[str] = set()

    def _claim_next() -> tuple[dict[str, Any] | None, str]:
        d = _load_queue_doc()
        pending = list(d.get("pending") or [])
        in_fl = dict(d.get("in_flight") or {})
        # Prune stale in_flight (> 30m)
        now_t = int(time.time())
        in_fl = {k: v for k, v in in_fl.items() if now_t - int(v.get("dispatched_at") or 0) < 1800}
        busy_peers = {str(v.get("peer") or "").lower() for v in in_fl.values()} | used_peers
        for idx, item in enumerate(pending):
            sel = select_capable_idle_peer(
                item["workload_class"],
                item.get("require_caps") or [],
                peers_summary=peers_summary,
                cfg=cfg,
            )
            cand_peer = sel.get("selected_peer")
            if cand_peer and cand_peer.lower() not in busy_peers:
                picked = pending.pop(idx)
                picked["dispatched_at"] = now_t
                picked["peer"] = cand_peer
                picked["status"] = "dispatched"
                in_fl[picked["item_id"]] = picked
                d["pending"] = pending
                d["in_flight"] = in_fl
                swarm_protocol._atomic_write_json(_queue_path(), d)
                return picked, cand_peer
        return None, ""

    item, peer = swarm_protocol._with_lock("offload_queue", _claim_next)
    if not item or not peer:
        return {"ok": True, "dispatched": 0, "reason": "no_matching_idle_peer"}

    used_peers.add(peer.lower())
    res = dispatch_fn(
        objective=item["objective"],
        peer=peer,
        reply_channel=item.get("origin_reply_channel") or "",
        delivery_mode="backchannel",
        priority=int(item.get("priority") or 35),
        timeout_sec=int(cfg.get("offload_timeout_sec", 900)),
        execution_class=str(item.get("execution_class") or "failback"),
        workload_class=item["workload_class"],
        is_idle_offload=True,
        wait_for_completion=False,
        async_mode=True,
    )
    if res.get("ok"):
        tid = str(res.get("task_id") or "")
        record_offload_dispatch(tid, peer, item["workload_class"], ok=True, status="dispatched")
        dispatched.append({"item_id": item["item_id"], "task_id": tid, "peer": peer, "workload_class": item["workload_class"]})
    else:
        # Re-queue cleanly up to 2 retries
        def _requeue() -> None:
            d = _load_queue_doc()
            d.get("in_flight", {}).pop(item["item_id"], None)
            if int(item.get("retries") or 0) < 2:
                item["retries"] = int(item.get("retries") or 0) + 1
                item["status"] = "pending"
                d["pending"].append(item)
            swarm_protocol._atomic_write_json(_queue_path(), d)
        swarm_protocol._with_lock("offload_queue", _requeue)
    return {"ok": True, "dispatched": len(dispatched), "items": dispatched}


def get_offload_status(*, peers_summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return full Fleet Capability Matrix, offload policy, daily quotas, backlog & history."""
    cfg = load_offload_config()
    usage = _read_usage()
    qdoc = _load_queue_doc()
    if peers_summary is None:
        try:
            import swarm_daemon  # noqa: E402
            peers_summary = swarm_daemon.summarize_peers_and_recommendations()
        except Exception:
            peers_summary = {"self_node": swarm_protocol._local_node_id(), "self_compute_telemetry": {}, "peers": []}

    self_node = str(peers_summary.get("self_node") or swarm_protocol._local_node_id())
    self_ct = peers_summary.get("self_compute_telemetry") or {}
    self_live = collect_live_fifo_and_helper_state(
        structured_caps=self_ct.get("structured_capabilities"),
        role_state="standby" if peers_summary.get("role") == "standby" else "online",
    )
    self_sc = self_ct.get("structured_capabilities") or {}
    matrix: list[dict[str, Any]] = [{
        "node_id": self_node,
        "is_self": True,
        "state": "standby" if peers_summary.get("role") == "standby" else "online",
        "gpu_summary": self_ct.get("gpu_summary", "CPU"),
        "active_model": self_ct.get("active_model", ""),
        "tok_per_sec": self_ct.get("tok_per_sec") or self_ct.get("estimated_tok_per_sec") or 0,
        "rtt_ms": 0,
        "tools": self_sc.get("tools") or self_ct.get("capabilities") or [],
        "modules": self_sc.get("modules") or [],
        "node_bound": self_sc.get("node_bound") or list(NODE_BOUND_DOMAINS),
        "fifo_status": self_live["fifo_status"],
        "helper_status": self_live["helper_status"],
    }]

    for p in (peers_summary.get("peers") or []):
        ct = p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {}
        sc = ct.get("structured_capabilities") if isinstance(ct.get("structured_capabilities"), dict) else {}
        fifo = ct.get("fifo_status") if isinstance(ct.get("fifo_status"), dict) else (p.get("fifo_status") if isinstance(p.get("fifo_status"), dict) else {})
        hs = ct.get("helper_status") if isinstance(ct.get("helper_status"), dict) else (p.get("helper_status") if isinstance(p.get("helper_status"), dict) else {})
        matrix.append({
            "node_id": p.get("node_id"),
            "is_self": False,
            "state": p.get("state", "online"),
            "gpu_summary": ct.get("gpu_summary", "unreported"),
            "active_model": ct.get("active_model", ""),
            "tok_per_sec": ct.get("tok_per_sec") or ct.get("estimated_tok_per_sec") or 0,
            "rtt_ms": p.get("ewma_rtt_ms"),
            "tools": sc.get("tools") or ct.get("capabilities") or [],
            "modules": sc.get("modules") or [],
            "node_bound": sc.get("node_bound") or list(NODE_BOUND_DOMAINS),
            "fifo_status": fifo,
            "helper_status": hs,
        })

    return {
        "ok": True,
        "config": cfg,
        "valid_classes": list(VALID_OFFLOAD_CLASSES),
        "node_bound_domains": sorted(NODE_BOUND_DOMAINS),
        "helped_24h": usage["helped_24h"],
        "offloaded_24h": usage["offloaded_24h"],
        "pending_count": len(qdoc.get("pending") or []),
        "pending": (qdoc.get("pending") or [])[:20],
        "in_flight_count": len(qdoc.get("in_flight") or {}),
        "history": usage["history"][:20],
        "fleet_matrix": matrix,
    }
