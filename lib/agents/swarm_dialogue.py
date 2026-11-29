#!/usr/bin/env python3
"""Blue Lodge Sovereign Swarm — Autonomous Constrained MQTT Peer Dialogue Engine (v2.4).

Implements Phases B + C of docs/SWARM_AUTONOMOUS_DIALOGUE_PLAN.md:
- Single tunable hyperparameters config (.george/swarm/dialogue_config.json) with env overrides.
- Backward-compatible structured dialogue envelope over bl/<ring_id>/agent/{direct/<node>,chat}.
- Per-thread HLC-ordered forensic archive (.george/swarm/threads/<thread_id>.jsonl) & index.
- Hybrid activation: coalescing debounced wake trigger + periodic idle batch sweep +
  staggered skip-if-nothing-new periodic check-in.
- Strict human-first preemption (P30 FIFO lease, defers when local human active or standby),
  rolling 24h turn budget, per-peer wake cooldown, 3+ node broadcast anti-storm rule,
  3-gram novelty auto-downgrade to closure, and configurable disabled_tools deny-list.
- Automatic thread-close distillation -> journal_write "swarm_encounter" (journal.md ->
  scene_materialize_now -> Sediment decay), Salience & Grounding Filter gating promotion to
  .george/memories/swarm_<date>_<thread_id>.md (with require_memory_approval toggle), and
  Master (#1) Discord summary on multi-turn thread closure.

Stdlib only (100% compatible with mobile/Termux, SBC, WSL2, k3s, and desktop Linux).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(LODGE_DIR / "lib" / "agents"))

import swarm_protocol  # noqa: E402

THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
TOPIC_TAG_RE = re.compile(r"^[a-z0-9._-]{1,48}$")
TOOL_NAME_RE = re.compile(r"^[+]?[a-z0-9_]{2,48}$")
DISCORD_CHANNEL_ID_RE = re.compile(r"^[0-9]{15,22}$")

VALID_DIALOGUE_MODES = ("off", "passive", "batch_only", "active")
VALID_INTENTS = ("checkin", "question", "peer_review", "debate", "handoff", "reflection", "ack", "closure")
VALID_URGENCIES = ("passive", "batch", "wake")
TERMINAL_INTENTS = frozenset({"ack", "closure"})

DEFAULT_DIALOGUE_CONFIG: dict[str, Any] = {
    "dialogue_mode": "active",
    "sweep_interval_sec": 900,
    "wake_debounce_sec": 30,
    "wake_cooldown_sec": 240,
    "checkin_interval_sec": 28800,
    "max_thread_messages": 10,
    "max_react_turns_per_reply": 200,
    "reply_timeout_sec": 1200,
    "daily_turn_budget": 24,
    "lease_priority": 30,
    "disabled_tools": [],
    "require_memory_approval": False,
    "discord_summary_on_master_close": True,
    "novelty_overlap_cutoff": 0.72,
    "delegate_sync_grace_sec": 15,
    "delegate_await_timeout_sec": 600,
}

_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "sweep_interval_sec": (60, 14400),
    "wake_debounce_sec": (5, 180),
    "wake_cooldown_sec": (15, 3600),
    "checkin_interval_sec": (0, 86400),
    "max_thread_messages": (2, 32),
    "max_react_turns_per_reply": (5, 200),
    "reply_timeout_sec": (60, 2400),
    "daily_turn_budget": (0, 200),
    "lease_priority": (10, 60),
    "delegate_sync_grace_sec": (0, 60),
    "delegate_await_timeout_sec": (60, 3600),
}

_BOOL_KEYS = frozenset({"require_memory_approval", "discord_summary_on_master_close"})

# Process-wide single-flight serialization lock for local dialogue/curiosity replies on 1-slot GPUs.
# Prevents DialogueWakeManager timers and background sweep_pending_threads() from spawning
# concurrent ReAct turns that immediately collide and preempt each other on the FIFO GPU slot.
_DIALOGUE_EXEC_LOCK = threading.Lock()
_TIMEOUT_RETRY_COUNTS: dict[str, int] = {}
_MAX_TIMEOUT_RETRIES = 2


# ── Storage Paths ────────────────────────────────────────────────────────────

def _config_path() -> Path:
    return swarm_protocol._swarm_dir() / "dialogue_config.json"


def _threads_dir() -> Path:
    d = swarm_protocol._swarm_dir() / "threads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _threads_index_path() -> Path:
    return swarm_protocol._swarm_dir() / "threads_index.json"


def _cursor_path() -> Path:
    return swarm_protocol._swarm_dir() / "inbox_cursor.json"


def _budget_path() -> Path:
    return swarm_protocol._swarm_dir() / "dialogue_budget.json"


def _pending_memory_dir() -> Path:
    d = swarm_protocol._swarm_dir() / "pending_memory"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _last_checkin_path() -> Path:
    return swarm_protocol._swarm_dir() / "last_checkin_state.json"


def _templates_path() -> Path:
    return LODGE_DIR / "data" / "prompts" / "swarm_dialogues.json"


def load_templates() -> dict[str, Any]:
    p = _templates_path()
    if p.is_file():
        try:
            doc = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(doc, dict):
                return doc
        except Exception:
            pass
    return {"schema_version": 1, "receiving_system_framing": "", "templates": {}}


# ── Unified Tunable Config Store ─────────────────────────────────────────────

def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _sanitize_disabled_tools(val: Any) -> list[str]:
    if isinstance(val, str):
        raw_items = [x.strip().lower() for x in val.split(",") if x.strip()]
    elif isinstance(val, list):
        raw_items = [str(x).strip().lower() for x in val if str(x).strip()]
    else:
        return []
    out: list[str] = []
    for item in raw_items:
        if TOOL_NAME_RE.fullmatch(item) and item not in out:
            out.append(item)
    return out[:64]


def _validate_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_DIALOGUE_CONFIG)
    for k, v in (raw or {}).items():
        if k == "dialogue_mode":
            s = str(v or "").strip().lower()
            if s in VALID_DIALOGUE_MODES:
                cfg[k] = s
        elif k in _INT_BOUNDS:
            lo, hi = _INT_BOUNDS[k]
            try:
                iv = int(v)
                if k == "checkin_interval_sec" and iv == 0:
                    cfg[k] = 0
                elif k == "checkin_interval_sec":
                    cfg[k] = max(3600, min(hi, iv))
                else:
                    cfg[k] = max(lo, min(hi, iv))
            except (TypeError, ValueError):
                pass
        elif k in _BOOL_KEYS:
            cfg[k] = _parse_bool(v, bool(DEFAULT_DIALOGUE_CONFIG[k]))
        elif k == "novelty_overlap_cutoff":
            try:
                fv = float(v)
                cfg[k] = round(max(0.40, min(0.95, fv)), 3)
            except (TypeError, ValueError):
                pass
        elif k == "disabled_tools":
            cfg[k] = _sanitize_disabled_tools(v)
    return cfg


def load_dialogue_config(*, apply_env: bool = True) -> dict[str, Any]:
    stored = swarm_protocol._read_json(_config_path(), {})
    cfg = _validate_config(stored if isinstance(stored, dict) else {})
    if apply_env:
        env_map = {
            "SWARM_DIALOGUE_MODE": "dialogue_mode",
            "SWARM_INBOX_SWEEP_SEC": "sweep_interval_sec",
            "SWARM_DIALOGUE_WAKE_DEBOUNCE_SEC": "wake_debounce_sec",
            "SWARM_DIALOGUE_WAKE_COOLDOWN_SEC": "wake_cooldown_sec",
            "SWARM_DIALOGUE_CHECKIN_SEC": "checkin_interval_sec",
            "SWARM_DIALOGUE_MAX_MESSAGES": "max_thread_messages",
            "SWARM_DIALOGUE_MAX_REACT_TURNS": "max_react_turns_per_reply",
            "SWARM_DIALOGUE_REPLY_TIMEOUT_SEC": "reply_timeout_sec",
            "SWARM_DIALOGUE_MAX_TURNS_PER_DAY": "daily_turn_budget",
            "SWARM_DIALOGUE_LEASE_PRIORITY": "lease_priority",
            "SWARM_DIALOGUE_DISABLED_TOOLS": "disabled_tools",
            "SWARM_DIALOGUE_REQUIRE_MEMORY_APPROVAL": "require_memory_approval",
            "SWARM_DIALOGUE_DISCORD_SUMMARY": "discord_summary_on_master_close",
            "SWARM_DIALOGUE_NOVELTY_CUTOFF": "novelty_overlap_cutoff",
            "SWARM_DELEGATE_SYNC_GRACE_SEC": "delegate_sync_grace_sec",
            "SWARM_DELEGATE_AWAIT_TIMEOUT_SEC": "delegate_await_timeout_sec",
        }
        overrides: dict[str, Any] = {}
        for env_k, cfg_k in env_map.items():
            ev = os.environ.get(env_k)
            if ev is not None and ev.strip() != "":
                overrides[cfg_k] = ev
        if overrides:
            merged = dict(cfg)
            merged.update(overrides)
            cfg = _validate_config(merged)
    return cfg


def update_dialogue_config(patch: dict[str, Any]) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        cur = swarm_protocol._read_json(_config_path(), {})
        merged = dict(DEFAULT_DIALOGUE_CONFIG)
        if isinstance(cur, dict):
            merged.update(cur)
        for k, v in (patch or {}).items():
            if k in DEFAULT_DIALOGUE_CONFIG:
                merged[k] = v
        clean = _validate_config(merged)
        swarm_protocol._atomic_write_json(_config_path(), clean)
        return clean

    return swarm_protocol._with_lock("dialogue_config", _op)


def reset_dialogue_config() -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        clean = dict(DEFAULT_DIALOGUE_CONFIG)
        swarm_protocol._atomic_write_json(_config_path(), clean)
        return clean

    return swarm_protocol._with_lock("dialogue_config", _op)


# ── Envelope Builder & Thread Forensic Archive ───────────────────────────────

def new_thread_id(prefix: str = "dlg") -> str:
    return f"{prefix}_{int(time.time())}_{secrets.token_hex(4)}"


def build_dialogue_payload(
    *,
    message: str,
    to: str = "",
    agent: str = "",
    thread_id: str = "",
    in_reply_to: int | None = None,
    turn_index: int = 1,
    max_thread_messages: int | None = None,
    intent: str = "question",
    urgency: str = "batch",
    expects_reply: bool | None = None,
    topic_tag: str = "general",
    template: str = "",
    context_refs: list[str] | None = None,
) -> dict[str, Any]:
    """Construct a backward-compatible v2.4 agent_chat payload with structured dialogue headers."""
    cfg = load_dialogue_config()
    tpls = load_templates().get("templates") or {}
    tpl = tpls.get(template) if (template and isinstance(tpls, dict)) else None
    if isinstance(tpl, dict):
        if intent == "question" and tpl.get("intent"):
            intent = str(tpl["intent"])
        if urgency == "batch" and tpl.get("urgency"):
            urgency = str(tpl["urgency"])
        if max_thread_messages is None and tpl.get("default_max_messages"):
            max_thread_messages = int(tpl["default_max_messages"])
        if topic_tag == "general" and tpl.get("topic_tag"):
            topic_tag = str(tpl["topic_tag"])

    clean_intent = intent.strip().lower() if intent else "question"
    if clean_intent not in VALID_INTENTS:
        clean_intent = "question"
    clean_urgency = urgency.strip().lower() if urgency else "batch"
    if clean_urgency not in VALID_URGENCIES:
        clean_urgency = "batch"
    clean_tag = re.sub(r"[^a-z0-9._-]+", "_", (topic_tag or "general").strip().lower()).strip("._-")[:48] or "general"

    tid = (thread_id or "").strip()
    if not tid or not THREAD_ID_RE.fullmatch(tid):
        tid = new_thread_id("dlg")

    max_msgs = int(max_thread_messages if max_thread_messages is not None else cfg["max_thread_messages"])
    max_msgs = max(2, min(32, max_msgs))
    t_idx = max(1, int(turn_index or 1))
    if expects_reply is None:
        exp_rep = (clean_intent not in TERMINAL_INTENTS) and (t_idx < max_msgs)
    else:
        exp_rep = bool(expects_reply) and (clean_intent not in TERMINAL_INTENTS) and (t_idx < max_msgs)
    if not exp_rep and clean_urgency == "wake" and clean_intent in TERMINAL_INTENTS:
        clean_urgency = "passive"

    refs = [str(x).strip()[:200] for x in (context_refs or []) if str(x).strip()][:12]
    payload: dict[str, Any] = {
        "type": "agent_chat",
        "agent": agent or swarm_protocol._local_node_id(),
        "to": to or "all",
        "thread_id": tid,
        "in_reply_to": int(in_reply_to) if in_reply_to is not None else None,
        "turn_index": t_idx,
        "max_thread_messages": max_msgs,
        "intent": clean_intent,
        "urgency": clean_urgency,
        "expects_reply": exp_rep,
        "topic_tag": clean_tag,
        "context_refs": refs,
        "message": str(message or ""),
    }
    if template:
        payload["template"] = str(template)[:48]
    return payload


def _thread_file(thread_id: str) -> Path:
    if not THREAD_ID_RE.fullmatch(thread_id):
        raise ValueError(f"Invalid thread_id: {thread_id!r}")
    return _threads_dir() / f"{thread_id}.jsonl"


def read_thread_turns(thread_id: str) -> list[dict[str, Any]]:
    p = _thread_file(thread_id)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


def record_dialogue_turn(
    *,
    direction: str,
    frame: dict[str, Any],
    ring_id: str = "",
    topic: str = "",
    channel: str = "direct",
) -> dict[str, Any]:
    """Append an inbound or outbound signed dialogue turn to threads/<thread_id>.jsonl & update threads_index.json."""
    now_ts = int(time.time())
    tid = str(frame.get("thread_id") or "").strip()
    if not tid or not THREAD_ID_RE.fullmatch(tid):
        # Legacy chat frame without thread_id: synthesize deterministic per-sender legacy thread
        snd = re.sub(r"[^A-Za-z0-9_-]+", "_", str(frame.get("sender") or "peer"))
        tid = f"legacy_{snd}_{now_ts // 3600}"

    sender = str(frame.get("sender") or swarm_protocol._local_node_id())
    to_node = str(frame.get("to") or "all")
    self_node = swarm_protocol._local_node_id()
    peer_node = to_node if (direction == "outbound" and to_node != "all") else (sender if sender != self_node else to_node)

    intent = str(frame.get("intent") or "question").strip().lower()
    if intent not in VALID_INTENTS:
        intent = "question"
    urgency = str(frame.get("urgency") or "passive").strip().lower()
    if urgency not in VALID_URGENCIES:
        urgency = "passive"
    turn_index = int(frame.get("turn_index") or 1)
    max_msgs = int(frame.get("max_thread_messages") or load_dialogue_config()["max_thread_messages"])
    expects_reply = bool(frame.get("expects_reply", False)) and (intent not in TERMINAL_INTENTS) and (turn_index < max_msgs)
    topic_tag = str(frame.get("topic_tag") or "general")
    hlc = frame.get("hlc") if isinstance(frame.get("hlc"), dict) else {"ms": int(time.time() * 1000), "cnt": 0, "node": sender}
    hlc_ms = int(hlc.get("ms") or int(time.time() * 1000))

    rec = {
        "ts": now_ts,
        "direction": direction,
        "thread_id": tid,
        "ring_id": (ring_id or str(frame.get("ring_id") or "")).upper(),
        "topic": topic,
        "channel": channel,
        "sender": sender,
        "to": to_node,
        "agent": str(frame.get("agent") or ""),
        "seq": frame.get("seq"),
        "in_reply_to": frame.get("in_reply_to"),
        "hlc": hlc,
        "hlc_ms": hlc_ms,
        "turn_index": turn_index,
        "max_thread_messages": max_msgs,
        "intent": intent,
        "urgency": urgency,
        "expects_reply": expects_reply,
        "topic_tag": topic_tag,
        "context_refs": frame.get("context_refs") if isinstance(frame.get("context_refs"), list) else [],
        "message": str(frame.get("message") or ""),
    }

    def _op() -> dict[str, Any]:
        idx_doc = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
        threads = idx_doc.setdefault("threads", {})
        cur = threads.get(tid)
        # Post-closure guard (SP-7D51A4 / Gitea #638): once a thread is closed it is
        # immutable. A late echo (e.g. a wrong-ring closure frame or a debounced wake
        # racing the close) must NOT append to the archive nor mutate turn_count /
        # last_* — it would desync the index from the archive and the promoted digest
        # and produce duplicate turn_index labels. Classify the frame as a
        # post_closure_echo, keep a dropped_count counter, and let the wake gate
        # (should_wake_for_inbound: status closed -> not ok) reject it. An explicit
        # operator-reopen (meta.operator_reopen=true) re-arms the thread.
        fmeta = frame.get("meta") if isinstance(frame.get("meta"), dict) else {}
        if cur is not None and cur.get("status") == "closed" and not fmeta.get("operator_reopen"):
            cur["dropped_count"] = int(cur.get("dropped_count") or 0) + 1
            cur["dropped_last_ts"] = now_ts
            cur["dropped_last_reason"] = "post_closure_echo"
            swarm_protocol._atomic_write_json(_threads_index_path(), idx_doc)
            rec["post_closure_echo"] = True
            rec["expects_reply"] = False
            return cur
        if cur is None:
            cur = {
            "thread_id": tid,
            "ring_id": rec["ring_id"],
            "peer": peer_node,
            "topic_tag": topic_tag,
            "created_at": now_ts,
            "turn_count": 0,
            "max_thread_messages": max_msgs,
            "status": "open",
            "consolidated": False,
            "memory_promoted": False,
            "memory_pending_approval": False,
            "discord_summarized": False,
        }
        cur["ring_id"] = cur.get("ring_id") or rec["ring_id"]
        if peer_node and peer_node != "all":
            cur["peer"] = peer_node
        cur["topic_tag"] = topic_tag or cur.get("topic_tag") or "general"
        cur["turn_count"] = int(cur.get("turn_count") or 0) + 1
        cur["last_turn_index"] = max(int(cur.get("last_turn_index") or 0), turn_index)
        cur["max_thread_messages"] = max_msgs
        cur["last_intent"] = intent
        cur["last_urgency"] = urgency
        cur["last_sender"] = sender
        cur["last_seq"] = frame.get("seq")
        cur["last_hlc_ms"] = max(int(cur.get("last_hlc_ms") or 0), hlc_ms)
        cur["updated_at"] = now_ts
        cur["last_preview"] = rec["message"][:220]
        fmeta = frame.get("meta") if isinstance(frame.get("meta"), dict) else {}
        if fmeta.get("operator_reopen") and cur.get("status") == "closed":
            # Explicit operator-reopen re-arms the thread so subsequent turns flow normally
            cur["status"] = "open"
            cur.pop("closed_at", None)
        if fmeta.get("is_curiosity"):
            cur["is_curiosity"] = True
        if fmeta.get("spark_id") and not cur.get("spark_id"):
            cur["spark_id"] = str(fmeta["spark_id"])[:64]
        if fmeta.get("spark_source") and not cur.get("spark_source"):
            cur["spark_source"] = str(fmeta["spark_source"])[:64]
        if fmeta.get("source_scene_id") and not cur.get("source_scene_id"):
            # Only bind source_scene_id when it belongs to THIS node's local recall.db
            # (never reinstate a foreign peer's SQLite scene_id on this node!).
            src_owner = str(fmeta.get("source_scene_node") or "").strip().lower()
            if (direction == "outbound") or (src_owner and src_owner == self_node.lower()):
                try:
                    cur["source_scene_id"] = int(fmeta["source_scene_id"])
                    cur["source_scene_node"] = self_node
                except (TypeError, ValueError):
                    pass
        if fmeta.get("operator_seeded"):
            cur["operator_seeded"] = True
        if cur.get("status") != "muted":
            if intent == "closure" or turn_index >= max_msgs:
                cur["status"] = "closed"
                cur["closed_at"] = cur.get("closed_at") or now_ts
        threads[tid] = cur
        # Keep index bounded to most recent 300 threads
        if len(threads) > 300:
            oldest = sorted(threads.items(), key=lambda kv: int(kv[1].get("updated_at") or 0))[: len(threads) - 250]
            for old_tid, _ in oldest:
                threads.pop(old_tid, None)
        # Archive append (post-closure echoes returned early above and never reach here)
        tf = _thread_file(tid)
        with open(tf, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        os.chmod(tf, 0o600)
        swarm_protocol._atomic_write_json(_threads_index_path(), idx_doc)
        return cur

    meta = swarm_protocol._with_lock("dialogue_threads", _op)
    return {"record": rec, "thread": meta}


# ── Novelty Check, Budget, Cooldown & Human-Preemption Guards ────────────────

def _word_ngrams(text: str, n: int = 3) -> set[tuple[str, ...]]:
    toks = re.findall(r"[a-z0-9_./:-]+", (text or "").lower())
    if len(toks) < n:
        return {tuple(toks)} if toks else set()
    return {tuple(toks[i : i + n]) for i in range(len(toks) - n + 1)}


def compute_novelty_overlap(draft: str, prior_messages: list[str]) -> float:
    """Return maximum Jaccard 3-gram overlap of `draft` against recent prior messages (0.0..1.0)."""
    g_new = _word_ngrams(draft, 3)
    if not g_new:
        return 1.0
    max_ov = 0.0
    for prev in prior_messages[-2:]:
        g_prev = _word_ngrams(prev, 3)
        if not g_prev:
            continue
        inter = len(g_new & g_prev)
        union = len(g_new | g_prev)
        if union > 0:
            max_ov = max(max_ov, inter / union)
    return round(max_ov, 4)


def _daily_turns_used(now: float | None = None) -> int:
    """Return count of autonomous dialogue/curiosity turns consumed in the rolling 24h window."""
    now_ts = int(time.time()) if now is None else int(now)
    doc = swarm_protocol._read_json(_budget_path(), {"turns": []})
    cutoff = now_ts - 86400
    return sum(1 for t in (doc.get("turns") or []) if int(t or 0) >= cutoff)


def check_and_consume_budget(*, peer: str, dry_run: bool = False, now: float | None = None) -> tuple[bool, str, dict[str, Any]]:
    """Enforce rolling 24h daily_turn_budget and per-peer wake_cooldown_sec."""
    cfg = load_dialogue_config()
    now_ts = int(time.time()) if now is None else int(now)
    budget_cap = int(cfg["daily_turn_budget"])
    cooldown_sec = int(cfg["wake_cooldown_sec"])

    def _op() -> tuple[bool, str, dict[str, Any]]:
        doc = swarm_protocol._read_json(_budget_path(), {"turns": [], "peer_last_wake": {}})
        cutoff = now_ts - 86400
        turns = [int(t) for t in (doc.get("turns") or []) if int(t) >= cutoff]
        peer_last = doc.get("peer_last_wake") if isinstance(doc.get("peer_last_wake"), dict) else {}

        if budget_cap <= 0 or len(turns) >= budget_cap:
            return False, "daily_budget_exhausted", {"used_24h": len(turns), "cap": budget_cap}
        last_p = int(peer_last.get(peer, 0) or 0)
        if last_p and (now_ts - last_p) < cooldown_sec:
            rem = cooldown_sec - (now_ts - last_p)
            return False, f"peer_cooldown_{rem}s", {"used_24h": len(turns), "cap": budget_cap, "cooldown_remaining_sec": rem}

        if not dry_run:
            turns.append(now_ts)
            peer_last[peer] = now_ts
            doc["turns"] = turns
            doc["peer_last_wake"] = peer_last
            swarm_protocol._atomic_write_json(_budget_path(), doc)
        return True, "ok", {"used_24h": len(turns), "cap": budget_cap}

    return swarm_protocol._with_lock("dialogue_budget", _op)


def is_local_human_active() -> tuple[bool, str]:
    """Return (True, reason) if a local human session or standby mode should defer autonomous dialogue."""
    st = swarm_protocol.load_swarm_state()
    if st.get("role") == "standby":
        return True, "node_in_standby"
    gdir = swarm_protocol._george_dir()
    if (gdir / "interactive.lock").exists():
        return True, "interactive_lock_present"
    active_dir = gdir / "discord_sessions" / "active"
    if active_dir.is_dir():
        for pf in active_dir.glob("task_*.pid"):
            try:
                pid = int(pf.read_text(encoding="utf-8", errors="ignore").strip())
                if pid > 1:
                    os.kill(pid, 0)
                    return True, f"active_discord_session:{pid}"
            except Exception:
                continue
    return False, "idle"


def should_wake_for_inbound(rec: dict[str, Any], thread_meta: dict[str, Any], *, self_node: str = "") -> tuple[bool, str]:
    """Deterministic pre-LLM filter: decide whether an inbound dialogue turn is eligible to wake this node."""
    cfg = load_dialogue_config()
    mode = cfg["dialogue_mode"]
    if mode in ("off", "passive"):
        return False, f"dialogue_mode_{mode}"
    if thread_meta.get("status") in ("closed", "muted"):
        return False, f"thread_{thread_meta.get('status')}"
    intent = str(rec.get("intent") or "question")
    if intent in TERMINAL_INTENTS:
        return False, f"terminal_intent_{intent}"
    if not rec.get("expects_reply", False):
        return False, "expects_reply_false"
    if int(rec.get("turn_index") or 1) >= int(rec.get("max_thread_messages") or cfg["max_thread_messages"]):
        return False, "max_thread_messages_reached"

    self_n = (self_node or swarm_protocol._local_node_id()).lower()
    if str(rec.get("sender") or "").lower() == self_n:
        return False, "self_sender"

    # 3+ node broadcast anti-storm rule: reply to broadcast only if explicitly addressed or Rank #1 Master
    if rec.get("channel") == "broadcast":
        msg_low = str(rec.get("message") or "").lower()
        addressed = (f"@{self_n}" in msg_low) or (f"{self_n}:" in msg_low) or (f"brother {self_n}" in msg_low)
        st = swarm_protocol.load_swarm_state()
        own_rid = str((st.get("own_ring") or {}).get("ring_id") or "").upper()
        is_master = bool(own_rid and own_rid == str(rec.get("ring_id") or "").upper())
        if not addressed and not is_master:
            return False, "broadcast_not_addressed_and_not_master"

    # Check wake trigger vs batch-only mode
    urg = str(rec.get("urgency") or "passive")
    msg_str = str(rec.get("message") or "").lstrip()
    explicit_wake_prefix = msg_str.lower().startswith(f"@{self_n}:") or msg_str.startswith("[WAKE]")
    if urg == "passive" and not explicit_wake_prefix:
        return False, "urgency_passive"
    if mode == "batch_only":
        return True, "eligible_batch"
    if urg == "wake" or explicit_wake_prefix:
        return True, "eligible_wake"
    return True, "eligible_batch"


_YIELD_BACKOFF_SCHEDULE_SEC = (120, 300, 600, 1200)
MAX_DIALOGUE_YIELDS_PER_TURN = 4


def _yield_state_path() -> Path:
    return swarm_protocol._swarm_dir() / "dialogue_yields.json"


def _yield_key(thread_id: str, hlc_ms: int) -> str:
    return f"{thread_id}:{int(hlc_ms or 0)}"


def _get_yield_state(thread_id: str, hlc_ms: int) -> dict[str, Any]:
    doc = swarm_protocol._read_json(_yield_state_path(), {"yields": {}})
    return dict((doc.get("yields") or {}).get(_yield_key(thread_id, hlc_ms)) or {})


def _record_yield_state(thread_id: str, hlc_ms: int, now_ts: int | None = None) -> dict[str, Any]:
    ts = int(now_ts if now_ts is not None else time.time())
    key = _yield_key(thread_id, hlc_ms)

    def _op() -> dict[str, Any]:
        doc = swarm_protocol._read_json(_yield_state_path(), {"yields": {}})
        ymap = doc.setdefault("yields", {})
        prev = dict(ymap.get(key) or {})
        cnt = int(prev.get("count") or 0) + 1
        delay = _YIELD_BACKOFF_SCHEDULE_SEC[min(cnt - 1, len(_YIELD_BACKOFF_SCHEDULE_SEC) - 1)]
        rec = {"count": cnt, "last_yield_ts": ts, "next_retry_ts": ts + delay, "backoff_sec": delay}
        ymap[key] = rec
        # Prune old entries (> 200)
        if len(ymap) > 200:
            oldest = sorted(ymap.items(), key=lambda kv: int((kv[1] or {}).get("last_yield_ts") or 0))[: len(ymap) - 150]
            for k, _ in oldest:
                ymap.pop(k, None)
        swarm_protocol._atomic_write_json(_yield_state_path(), doc)
        return rec

    return swarm_protocol._with_lock("dialogue_cursor", _op)


def _clear_yield_state(thread_id: str, hlc_ms: int) -> None:
    key = _yield_key(thread_id, hlc_ms)

    def _op() -> None:
        doc = swarm_protocol._read_json(_yield_state_path(), {"yields": {}})
        ymap = doc.get("yields") or {}
        if key in ymap:
            ymap.pop(key, None)
            swarm_protocol._atomic_write_json(_yield_state_path(), doc)

    swarm_protocol._with_lock("dialogue_cursor", _op)


def _get_thread_cursor(thread_id: str) -> int:
    doc = swarm_protocol._read_json(_cursor_path(), {"cursors": {}})
    return int((doc.get("cursors") or {}).get(thread_id, 0) or 0)


def _set_thread_cursor(thread_id: str, hlc_ms: int) -> None:
    def _op() -> None:
        doc = swarm_protocol._read_json(_cursor_path(), {"cursors": {}})
        cursors = doc.setdefault("cursors", {})
        prev = int(cursors.get(thread_id, 0) or 0)
        if hlc_ms > prev:
            cursors[thread_id] = int(hlc_ms)
            swarm_protocol._atomic_write_json(_cursor_path(), doc)

    swarm_protocol._with_lock("dialogue_cursor", _op)


# ── Phase C: Grounding Filter, Journal/Memory Consolidation & Master Discord Summary ─

_ANCHOR_PATTERNS = (
    ("commit", re.compile(r"\b(?:commit|sha)\s*[:=#]?\s*([0-9a-f]{7,40})\b", re.I)),
    ("url", re.compile(r"(https?://[^\s\)\]>\"']{8,})", re.I)),
    ("file", re.compile(r"\b((?:lib|scripts|web|docs|data|tests|configs|\.george)/[A-Za-z0-9_./-]{3,80})\b")),
    ("scene", re.compile(r"\bscene\s*[:#]\s*([0-9]{1,8})\b", re.I)),
    ("verified", re.compile(r"\b(PASS=\d+|passed\s*\(\d+\s*total\)|\"ok\"\s*:\s*true|elapsed_ms|tok/s)\b", re.I)),
)

# Anchor-kind ranking (SP-E2D407 / Gitea #635): web-scrape URLs are the weakest
# grounding kind (any peer can cite any URL), while commit/file/scene/verified
# anchors are verifiable local repo or execution evidence. A thread anchored
# ONLY by URLs is still *grounded* (>=2 URL anchors) but is classified
# 'grounded_weak_url_only' so Phase C consolidation skips memory promotion
# (journal digest may still close the thread).
GROUNDED_WEAK_URL_ONLY = "grounded_weak_url_only"
_STRONG_ANCHOR_KINDS = ("commit", "file", "scene", "verified")


def _anchor_kind(ref: str) -> str:
    """Classify an anchor string into its grounding kind ('url' = weak, else a strong kind)."""
    r = str(ref or "").strip()
    if not r:
        return ""
    low = r.lower()
    if low.startswith("url:") or re.match(r"^https?://", low):
        return "url"
    head = low.split(":", 1)[0]
    if head in _STRONG_ANCHOR_KINDS:
        return head
    # Bare repository paths (e.g. 'lib/agents/swarm_dialogue.py') are file-class evidence.
    if "/" in r and " " not in r:
        return "file"
    # Unknown context_ref kinds keep historic strong treatment (no demotion regressions).
    return head or "ref"


def evaluate_thread_grounding(turns: list[dict[str, Any]]) -> tuple[bool, list[str], str]:
    """Salience & Grounding Filter: require >=1 strong anchor (or >=2 URL anchors)
    before a thread counts as grounded; returns 'grounded_weak_url_only' when only
    URL anchors exist so Phase C skips memory promotion into .george/memories/."""
    anchors: list[str] = []
    seen: set[str] = set()
    for t in turns:
        for ref in t.get("context_refs") or []:
            r = str(ref).strip()
            if r and r not in seen:
                seen.add(r)
                anchors.append(r)
        msg = str(t.get("message") or "")
        for kind, rx in _ANCHOR_PATTERNS:
            for m in rx.finditer(msg):
                val = f"{kind}:{m.group(1)}"
                if val not in seen:
                    seen.add(val)
                    anchors.append(val)
                    if len(anchors) >= 12:
                        break
            if len(anchors) >= 12:
                break
    if not anchors:
        return False, [], "ungrounded_no_verifiable_anchors"
    n_strong = sum(1 for a in anchors if _anchor_kind(a) != "url")
    if n_strong >= 1:
        return True, anchors, f"grounded_with_{len(anchors)}_anchors"
    if len(anchors) - n_strong >= 2:
        return True, anchors, GROUNDED_WEAK_URL_ONLY
    return False, anchors, "ungrounded_only_weak_url_anchor"


def _build_thread_digest_markdown(thread_id: str, meta: dict[str, Any], turns: list[dict[str, Any]], anchors: list[str]) -> str:
    participants = sorted({str(t.get("sender") or "") for t in turns if t.get("sender")})
    topic = str(meta.get("topic_tag") or "general")
    ring_id = str(meta.get("ring_id") or "-")
    # Anchor Closed At to the actual closure event timestamp (SP-4FE642 / Gitea #642)
    # so delayed consolidation sweeps never stamp a drifted wall-clock time.
    closed_epoch = 0
    for t in reversed(turns):
        if str(t.get("intent") or "") == "closure":
            try:
                hlc_ms = int(t.get("hlc_ms") or (t.get("hlc") or {}).get("ms") or 0)
                closed_epoch = (hlc_ms // 1000) if hlc_ms > 1_000_000_000_000 else int(t.get("ts") or 0)
            except (TypeError, ValueError):
                closed_epoch = 0
            if closed_epoch > 0:
                break
    if closed_epoch <= 0:
        try:
            closed_epoch = int(meta.get("closed_at") or 0)
        except (TypeError, ValueError):
            closed_epoch = 0
    closed_dt = (
        dt.datetime.fromtimestamp(closed_epoch, tz=dt.timezone.utc)
        if closed_epoch > 0
        else dt.datetime.now(dt.timezone.utc)
    )
    lines = [
        f"# Swarm Peer Dialogue Digest — `{thread_id}`",
        "",
        f"- **Participants:** {', '.join(participants) or 'unknown'}",
        f"- **Ring:** `{ring_id}` · **Topic:** `{topic}` · **Turns:** {len(turns)}",
        f"- **Closed At:** {closed_dt.strftime('%Y-%m-%d %H:%M UTC')}",
    ]
    if anchors:
        lines.append(f"- **Verified Anchors:** {', '.join(f'`{a}`' for a in anchors[:8])}")
    lines.append("")
    lines.append("## Key Exchange & Takeaways")
    # Label turns by ARCHIVE POSITION (enumerate over archived rows), never the
    # peer-asserted turn_index (SP-7D51A4 / Gitea #638): duplicate or wrong-ring
    # frames historically produced two "Turn 1" rows in a promoted digest.
    shown = turns[-8:]
    for n, t in enumerate(shown, start=len(turns) - len(shown) + 1):
        snd = t.get("sender") or "?"
        intent = t.get("intent") or "msg"
        snippet = re.sub(r"\s+", " ", str(t.get("message") or "")).strip()[:420]
        lines.append(f"- **Turn {n} ({snd} · `{intent}`):** {snippet}")
    return "\n".join(lines) + "\n"


def _write_journal_entry(digest_text: str) -> tuple[bool, str]:
    """Persist closed dialogue digest via lib/memory/journal.sh (triggers scene_materialize_now + Sediment)."""
    j_sh = LODGE_DIR / "lib" / "memory" / "journal.sh"
    if not j_sh.is_file():
        return False, "journal_sh_missing"
    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(swarm_protocol._george_dir())
    env["SWARM_JOURNAL_BODY"] = digest_text[:3000]
    try:
        r = subprocess.run(
            ["bash", "-c", 'source "$LODGE_DIR/lib/memory/journal.sh" >/dev/null 2>&1 && journal_write "swarm_encounter" "$SWARM_JOURNAL_BODY"'],
            env=env, capture_output=True, text=True, check=False, timeout=20,
        )
        return (r.returncode == 0), (r.stderr or r.stdout or "").strip()[:200]
    except Exception as exc:
        return False, str(exc)[:200]


def _post_master_discord_summary(summary_text: str) -> tuple[bool, str]:
    """Post a concise Discord summary when this Master (#1) node closes a multi-turn thread."""
    soc_sh = LODGE_DIR / "lib" / "comms" / "social.sh"
    if not soc_sh.is_file():
        return False, "social_sh_missing"
    ch = os.environ.get("SWARM_DIALOGUE_DISCORD_CHANNEL", "").strip()
    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(swarm_protocol._george_dir())
    env["SWARM_SUMMARY_MSG"] = summary_text[:1800]
    if ch and DISCORD_CHANNEL_ID_RE.fullmatch(ch):
        env["SWARM_SUMMARY_CH"] = ch
        cmd_str = 'source "$LODGE_DIR/lib/comms/social.sh" >/dev/null 2>&1 && discord_send "$SWARM_SUMMARY_CH" "$SWARM_SUMMARY_MSG"'
    else:
        cmd_str = (
            'source "$LODGE_DIR/lib/comms/social.sh" >/dev/null 2>&1 || exit 1; '
            '_owners="${DISCORD_OWNER_IDS:-${DISCORD_OWNER_ID:-}}"; '
            'if [ -z "$_owners" ] && declare -f api_get_key >/dev/null 2>&1; then '
            '  _owners=$(api_get_key "DISCORD_OWNER_IDS" 2>/dev/null || api_get_key "DISCORD_OWNER_ID" 2>/dev/null || true); '
            'fi; '
            '_first_owner=$(printf "%s" "$_owners" | tr "," "\n" | tr -d " \\t\\r" | grep -E "^[0-9]{15,22}$" | head -n 1); '
            'if [ -n "$_first_owner" ]; then '
            '  discord_dm "$_first_owner" "$SWARM_SUMMARY_MSG"; '
            'else '
            '  _def_ch=$(discord_default_channel 2>/dev/null || true); '
            '  [ -n "$_def_ch" ] && discord_send "$_def_ch" "$SWARM_SUMMARY_MSG" || exit 1; '
            'fi'
        )
    try:
        r = subprocess.run(["bash", "-c", cmd_str], env=env, capture_output=True, text=True, check=False, timeout=25)
        return (r.returncode == 0), (r.stderr or r.stdout or "").strip()[:200]
    except Exception as exc:
        return False, str(exc)[:200]


def consolidate_closed_thread(
    thread_id: str,
    *,
    force: bool = False,
    journal_writer: Callable[[str], tuple[bool, str]] | None = None,
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Distill a closed thread into journal.md, gated .george/memories/, and Master (#1) Discord summary."""
    if not THREAD_ID_RE.fullmatch(thread_id):
        return {"ok": False, "error": "invalid_thread_id"}

    # Atomically claim consolidation under dialogue_threads lock so concurrent MQTT closure +
    # background sweep + UI click can NEVER double-write journal/memories or double-DM!
    claim_now = int(time.time())

    def _claim() -> tuple[str, dict[str, Any] | None]:
        d = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
        t = (d.get("threads") or {}).get(thread_id)
        if not t:
            return "not_found", None
        if t.get("consolidated") and not force:
            return "already_consolidated", dict(t)
        in_prog = int(t.get("consolidating_at") or 0)
        if in_prog and (claim_now - in_prog) < 120 and not force:
            return "in_progress", dict(t)
        t["consolidating_at"] = claim_now
        swarm_protocol._atomic_write_json(_threads_index_path(), d)
        return "claimed", dict(t)

    claim_st, meta = swarm_protocol._with_lock("dialogue_threads", _claim)
    if claim_st == "not_found" or meta is None:
        return {"ok": False, "error": "thread_not_found"}
    if claim_st in ("already_consolidated", "in_progress"):
        return {"ok": True, "already_consolidated": True, "reason": claim_st, "thread_id": thread_id}

    def _release_claim() -> None:
        def _clr() -> None:
            d = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
            t = (d.get("threads") or {}).get(thread_id)
            if t is not None and "consolidating_at" in t:
                t.pop("consolidating_at", None)
                swarm_protocol._atomic_write_json(_threads_index_path(), d)

        swarm_protocol._with_lock("dialogue_threads", _clr)

    turns = read_thread_turns(thread_id)
    if not turns:
        _release_claim()
        return {"ok": False, "error": "empty_thread"}

    try:
        return _run_consolidation_body(
            thread_id,
            meta,
            turns,
            journal_writer=journal_writer,
            discord_poster=discord_poster,
        )
    finally:
        _release_claim()


def _run_consolidation_body(
    thread_id: str,
    meta: dict[str, Any],
    turns: list[dict[str, Any]],
    *,
    journal_writer: Callable[[str], tuple[bool, str]] | None = None,
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    cfg = load_dialogue_config()
    grounded, anchors, ground_reason = evaluate_thread_grounding(turns)
    digest_md = _build_thread_digest_markdown(thread_id, meta, turns, anchors)

    j_fn = journal_writer or _write_journal_entry
    j_ok, j_err = j_fn(digest_md)

    gdir = swarm_protocol._george_dir()
    date_tag = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    mem_path = ""
    mem_promoted = False
    mem_pending = False
    wj_scene_id: int | None = None
    wj_reinstated_id: int | None = None
    lora_exported = False

    # Weak-URL-only grounding (SP-E2D407): journal digest closes the thread, but
    # memory promotion (.george/memories/ + recall.db seeding + LoRA export) is skipped
    # UNLESS this is a dedicated external research / Intellectual Salon thread citing
    # >= 2 URLs across >= 2 distinct real hostnames (so philosophy/science/research
    # discussions populate Sleep-Cycle LoRA dreams without weakening generic URL gating).
    weak_url_only = (ground_reason == GROUNDED_WEAK_URL_ONLY)
    if weak_url_only:
        _salon_topics = {"intellectual_salon", "philosophy", "science", "history", "systems", "salon", "research", "ecology"}
        _is_salon = (
            str(meta.get("spark_source") or "").lower() == "intellectual_salon"
            or str(meta.get("topic_tag") or "").lower() in _salon_topics
        )
        if _is_salon:
            import urllib.parse
            _hosts = set()
            for _a in anchors:
                if _a.startswith("url:"):
                    _h = (urllib.parse.urlparse(_a[4:]).hostname or "").lower().lstrip("www.")
                    if _h and not _h.endswith(".example") and _h != "example.com":
                        _hosts.add(_h)
            if len(_hosts) >= 2:
                weak_url_only = False
    if grounded and not weak_url_only:
        if cfg["require_memory_approval"]:
            staged = _pending_memory_dir() / f"{thread_id}.md"
            try:
                import swarm_curiosity  # noqa: E402
                swarm_curiosity._atomic_write_text(staged, digest_md, mode=0o600)
            except Exception:
                staged.write_text(digest_md, encoding="utf-8")
                os.chmod(staged, 0o600)
            mem_path = str(staged)
            mem_pending = True
        else:
            mem_dir = gdir / "memories"
            mem_dir.mkdir(parents=True, exist_ok=True)
            mp = mem_dir / f"swarm_{date_tag}_{thread_id}.md"
            try:
                import swarm_curiosity  # noqa: E402
                swarm_curiosity._atomic_write_text(mp, digest_md, mode=0o600)
            except Exception:
                mp.write_text(digest_md, encoding="utf-8")
                os.chmod(mp, 0o600)
            mem_path = str(mp)
            mem_promoted = True
            # Seed Layer-1 William James recall.db (chunks + vivid scene + tags + cold reinstatement)
            # and export redacted grounded synthesis trace for overnight LoRA dream cycles.
            try:
                import swarm_curiosity  # noqa: E402
                self_n = swarm_protocol._local_node_id().lower()
                src_node = str(meta.get("source_scene_node") or "").strip().lower()
                local_src_sid = meta.get("source_scene_id") if (not src_node or src_node == self_n) else None
                wj = swarm_curiosity.seed_william_james_memory(
                    thread_id=thread_id,
                    title=f"Swarm Dialogue — {meta.get('topic_tag', 'general')} ({meta.get('peer', '?')})",
                    digest_md=digest_md,
                    memory_path=mem_path,
                    peer=str(meta.get("peer") or "peer"),
                    topic_tag=str(meta.get("topic_tag") or "general"),
                    intent=str(meta.get("last_intent") or "reflection"),
                    anchors=anchors,
                    source_scene_id=local_src_sid,
                    provenance_channel="swarm_mqtt",
                )
                if wj.get("ok"):
                    wj_scene_id = wj.get("scene_id")
                    wj_reinstated_id = wj.get("reinstated_scene_id")
                tr = swarm_curiosity.append_curiosity_lora_trace(
                    thread_id=thread_id,
                    peer=str(meta.get("peer") or "peer"),
                    topic_tag=str(meta.get("topic_tag") or "general"),
                    turns=turns,
                    anchors=anchors,
                    scene_id=wj_scene_id,
                    spark_id=str(meta.get("spark_id") or ""),
                )
                lora_exported = bool(tr.get("ok") and not tr.get("skipped"))
            except Exception:
                pass

    # Discord notification policy:
    # - Curiosity threads: strictly private DM to DISCORD_OWNER_ID(S) ONLY on grounded discovery or operator-seeded spark,
    #   and ONLY from a single responsible node (ring Master if master is a participant, else thread initiator) to prevent double-DMs.
    # - Standard peer dialogues: Master (#1) summary on multi-turn thread closure.
    st = swarm_protocol.load_swarm_state()
    self_node = swarm_protocol._local_node_id()
    meta_rid = str(meta.get("ring_id") or "").upper()
    own_rid = str((st.get("own_ring") or {}).get("ring_id") or "").upper()
    is_master_for_ring = bool(own_rid and own_rid == meta_rid)
    ring_master_node = ""
    if is_master_for_ring:
        ring_master_node = self_node
    elif meta_rid:
        for m in (st.get("memberships") or []):
            if str(m.get("ring_id") or "").upper() == meta_rid:
                ring_master_node = str(m.get("master_node") or "").strip()
                break
    initiator_node = str(turns[0].get("sender") or "").strip() if turns else ""
    peer_is_master = bool(ring_master_node and str(meta.get("peer") or "").strip().lower() == ring_master_node.lower())
    responsible_for_curiosity_dm = is_master_for_ring or (
        (not peer_is_master) and (initiator_node.lower() == self_node.lower())
    )
    is_curiosity = bool(meta.get("is_curiosity"))
    discord_sent = False
    discord_err = ""
    if is_curiosity and responsible_for_curiosity_dm and len(turns) >= 2 and not meta.get("discord_summarized"):
        try:
            import swarm_curiosity  # noqa: E402
            c_cfg = swarm_curiosity.load_curiosity_config()
            should_dm = (grounded and c_cfg.get("owner_dm_on_grounded", True)) or (
                bool(meta.get("operator_seeded")) and c_cfg.get("owner_dm_on_operator_seed", True)
            )
            if should_dm:
                last_msg = re.sub(r"\s+", " ", str(turns[-1].get("message") or "")).strip()[:500]
                sum_txt = (
                    f"**[Curiosity Discovery · `{thread_id}` · ring `{meta.get('ring_id') or '-'}`]**\n"
                    f"Peers: `{self_node}` ↔ `{meta.get('peer', '?')}` · "
                    f"Topic: `{meta.get('topic_tag', 'curiosity')}` · Turns: `{len(turns)}` · "
                    f"Memory: `{'vivid scene #' + str(wj_scene_id) if wj_scene_id else ('promoted' if mem_promoted else 'journal_only')}`"
                    + (f" · LoRA trace: `saved`" if lora_exported else "")
                    + f"\nTakeaway: {last_msg}"
                )
                dm_fn = discord_poster or swarm_curiosity.send_owner_curiosity_dm
                discord_sent, discord_err = dm_fn(sum_txt)
        except Exception as exc:
            discord_err = str(exc)[:160]
    elif (not is_curiosity) and cfg["discord_summary_on_master_close"] and is_master_for_ring and len(turns) >= 2 and not meta.get("discord_summarized"):
        last_msg = re.sub(r"\s+", " ", str(turns[-1].get("message") or "")).strip()[:500]
        sum_txt = (
            f"**[Swarm Dialogue Closed · `{thread_id}` · ring `{own_rid}`]**\n"
            f"Peers: `{swarm_protocol._local_node_id()}` ↔ `{meta.get('peer', '?')}` · "
            f"Topic: `{meta.get('topic_tag', 'general')}` · Turns: `{len(turns)}` · "
            f"Sleep Memory: `{'promoted' if mem_promoted else ('pending_approval' if mem_pending else 'journal_only')}`\n"
            f"Final Takeaway: {last_msg}"
        )
        d_fn = discord_poster or _post_master_discord_summary
        discord_sent, discord_err = d_fn(sum_txt)

    # Phase 2: Harvest grounded [SWARM_PROPOSAL] blocks into Dual-Master Gitea arbitration & Tier B/A queue
    harvested_proposals: list[dict[str, Any]] = []
    if grounded:
        try:
            import swarm_proposals  # noqa: E402
            p_res = swarm_proposals.harvest_thread_proposals(
                thread_id=thread_id,
                turns=turns,
                thread_meta=meta,
                anchors=anchors,
                discord_poster=discord_poster,
            )
            if isinstance(p_res, dict) and p_res.get("proposals"):
                harvested_proposals = list(p_res.get("proposals") or [])
        except Exception:
            pass

    def _mark() -> None:
        d = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
        t = (d.get("threads") or {}).get(thread_id)
        if t is not None:
            t["status"] = "closed"
            t["closed_at"] = t.get("closed_at") or int(time.time())
            t["consolidated"] = True
            t["grounded"] = grounded
            t["ground_reason"] = ground_reason
            t["anchors"] = anchors[:8]
            t["memory_promoted"] = mem_promoted
            t["memory_pending_approval"] = mem_pending
            t["memory_path"] = mem_path
            if wj_scene_id is not None:
                t["scene_id"] = wj_scene_id
            if wj_reinstated_id is not None:
                t["reinstated_scene_id"] = wj_reinstated_id
            if lora_exported:
                t["lora_trace_exported"] = True
            if discord_sent:
                t["discord_summarized"] = True
            if harvested_proposals:
                t["proposal_keys"] = [p.get("accept_key") for p in harvested_proposals if p.get("accept_key")]
            swarm_protocol._atomic_write_json(_threads_index_path(), d)

    swarm_protocol._with_lock("dialogue_threads", _mark)
    return {
        "ok": True,
        "thread_id": thread_id,
        "turn_count": len(turns),
        "grounded": grounded,
        "ground_reason": ground_reason,
        "anchors": anchors,
        "journal_written": j_ok,
        "journal_error": j_err,
        "memory_promoted": mem_promoted,
        "memory_pending_approval": mem_pending,
        "memory_path": mem_path,
        "scene_id": wj_scene_id,
        "reinstated_scene_id": wj_reinstated_id,
        "lora_trace_exported": lora_exported,
        "discord_summarized": discord_sent,
        "discord_error": discord_err,
        "proposals": harvested_proposals,
    }


def approve_pending_memory(thread_id: str) -> dict[str, Any]:
    """1-click operator approval: promote staged pending_memory/<thread_id>.md -> .george/memories/ + recall.db + LoRA."""
    if not THREAD_ID_RE.fullmatch(thread_id):
        return {"ok": False, "error": "invalid_thread_id"}
    staged = _pending_memory_dir() / f"{thread_id}.md"
    if not staged.is_file():
        return {"ok": False, "error": "no_pending_memory_for_thread"}
    content = staged.read_text(encoding="utf-8", errors="replace")
    date_tag = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    mem_dir = swarm_protocol._george_dir() / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    dest = mem_dir / f"swarm_{date_tag}_{thread_id}.md"
    try:
        import swarm_curiosity  # noqa: E402
        swarm_curiosity._atomic_write_text(dest, content, mode=0o600)
    except Exception:
        dest.write_text(content, encoding="utf-8")
        os.chmod(dest, 0o600)
    staged.unlink(missing_ok=True)

    idx_doc = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
    meta = (idx_doc.get("threads") or {}).get(thread_id) or {}
    turns = read_thread_turns(thread_id)
    wj_scene_id: int | None = None
    wj_reinstated_id: int | None = None
    lora_exported = False
    try:
        import swarm_curiosity  # noqa: E402
        anchors = list(meta.get("anchors") or [])
        self_n = swarm_protocol._local_node_id().lower()
        src_node = str(meta.get("source_scene_node") or "").strip().lower()
        local_src_sid = meta.get("source_scene_id") if (not src_node or src_node == self_n) else None
        wj = swarm_curiosity.seed_william_james_memory(
            thread_id=thread_id,
            title=f"Swarm Dialogue — {meta.get('topic_tag', 'general')} ({meta.get('peer', '?')})",
            digest_md=content,
            memory_path=str(dest),
            peer=str(meta.get("peer") or "peer"),
            topic_tag=str(meta.get("topic_tag") or "general"),
            intent=str(meta.get("last_intent") or "reflection"),
            anchors=anchors,
            source_scene_id=local_src_sid,
            provenance_channel="swarm_mqtt",
        )
        if wj.get("ok"):
            wj_scene_id = wj.get("scene_id")
            wj_reinstated_id = wj.get("reinstated_scene_id")
        if turns:
            tr = swarm_curiosity.append_curiosity_lora_trace(
                thread_id=thread_id,
                peer=str(meta.get("peer") or "peer"),
                topic_tag=str(meta.get("topic_tag") or "general"),
                turns=turns,
                anchors=anchors,
                scene_id=wj_scene_id,
                spark_id=str(meta.get("spark_id") or ""),
            )
            lora_exported = bool(tr.get("ok") and not tr.get("skipped"))
    except Exception:
        pass

    def _mark() -> None:
        d = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
        t = (d.get("threads") or {}).get(thread_id)
        if t is not None:
            t["memory_promoted"] = True
            t["memory_pending_approval"] = False
            t["memory_path"] = str(dest)
            if wj_scene_id is not None:
                t["scene_id"] = wj_scene_id
            if wj_reinstated_id is not None:
                t["reinstated_scene_id"] = wj_reinstated_id
            if lora_exported:
                t["lora_trace_exported"] = True
            swarm_protocol._atomic_write_json(_threads_index_path(), d)

    swarm_protocol._with_lock("dialogue_threads", _mark)
    return {
        "ok": True,
        "thread_id": thread_id,
        "memory_path": str(dest),
        "scene_id": wj_scene_id,
        "reinstated_scene_id": wj_reinstated_id,
        "lora_trace_exported": lora_exported,
    }


def set_thread_status(thread_id: str, status: str) -> dict[str, Any]:
    """Close or mute a dialogue thread (if closing, triggers consolidation)."""
    if not THREAD_ID_RE.fullmatch(thread_id) or status not in ("open", "closed", "muted"):
        return {"ok": False, "error": "invalid_args"}

    def _op() -> dict[str, Any] | None:
        d = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
        t = (d.get("threads") or {}).get(thread_id)
        if not t:
            return None
        t["status"] = status
        if status == "closed":
            t["closed_at"] = int(time.time())
        swarm_protocol._atomic_write_json(_threads_index_path(), d)
        return dict(t)

    updated = swarm_protocol._with_lock("dialogue_threads", _op)
    if not updated:
        return {"ok": False, "error": "thread_not_found"}
    if status == "closed" and not updated.get("consolidated"):
        cons = consolidate_closed_thread(thread_id)
        return {"ok": True, "thread": updated, "consolidation": cons}
    return {"ok": True, "thread": updated}


def list_threads(limit: int = 20) -> list[dict[str, Any]]:
    doc = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
    items = list((doc.get("threads") or {}).values())
    items.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
    return items[: max(1, min(limit, 100))]


# ── Autonomous Reply Execution & Action Parsing ──────────────────────────────

_ACTION_TAG_RE = re.compile(
    r"[`*_\"']*\[DIALOGUE_ACTION:\s*(reply|close|ack)\s*\][`*_\"']*"
    r"(?P<tail>(?:\s*\n\s*_\(Partial synthesis[^)]*\)_)?)\s*$",
    re.I,
)


def parse_dialogue_action(raw_text: str, *, is_final_turn: bool = False) -> tuple[str, str]:
    """Extract [DIALOGUE_ACTION: reply|close|ack] suffix from drafted reply and clean the text."""
    txt = (raw_text or "").strip()
    m = _ACTION_TAG_RE.search(txt)
    action = "reply"
    if m:
        action = m.group(1).lower()
        tail = (m.group("tail") or "").strip()
        head = txt[: m.start()].rstrip()
        txt = f"{head}\n\n{tail}" if (tail and head) else (head or tail)
    if is_final_turn and action == "reply":
        action = "close"
    return action, txt


def process_thread_reply(
    thread_id: str,
    *,
    publish_fn: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    runner_fn: Callable[..., tuple[bool, str, str, str]] | None = None,
    journal_writer: Callable[[str], tuple[bool, str]] | None = None,
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Process unread inbound turn(s) in `thread_id`, generate a grounded reply via ReAct, and publish it."""
    cfg = load_dialogue_config()
    if cfg["dialogue_mode"] in ("off", "passive") and not force:
        return {"ok": False, "skipped": True, "reason": f"dialogue_mode_{cfg['dialogue_mode']}"}

    idx_doc = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
    meta = (idx_doc.get("threads") or {}).get(thread_id)
    if not meta:
        return {"ok": False, "error": "thread_not_found"}
    if meta.get("status") in ("closed", "muted"):
        return {"ok": False, "skipped": True, "reason": f"thread_{meta.get('status')}"}

    turns = read_thread_turns(thread_id)
    if not turns:
        return {"ok": False, "skipped": True, "reason": "empty_thread"}

    self_node = swarm_protocol._local_node_id()
    cursor_ms = _get_thread_cursor(thread_id)
    unread = [
        t for t in turns
        if t.get("direction") == "inbound"
        and str(t.get("sender") or "").lower() != self_node.lower()
        and int(t.get("hlc_ms") or 0) > cursor_ms
    ]
    if not unread:
        return {"ok": True, "skipped": True, "reason": "no_unread_turns"}

    latest = unread[-1]
    ok_wake, wake_reason = should_wake_for_inbound(latest, meta, self_node=self_node)
    if not ok_wake and not force:
        _set_thread_cursor(thread_id, int(latest.get("hlc_ms") or 0))
        return {"ok": True, "skipped": True, "reason": wake_reason}

    # Human-first preemption check
    if not force:
        human_busy, h_reason = is_local_human_active()
        if human_busy:
            return {"ok": True, "deferred": True, "reason": h_reason}
        # Per-turn exponential yield backoff (prevents heterogeneous-compute yield storms
        # when a faster peer sends faster than this node's single-slot GPU can finish).
        _latest_hlc = int(latest.get("hlc_ms") or 0)
        _yst = _get_yield_state(thread_id, _latest_hlc)
        _now_s = int(time.time())
        if _yst and int(_yst.get("next_retry_ts") or 0) > _now_s:
            rem_s = int(_yst["next_retry_ts"]) - _now_s
            return {
                "ok": True,
                "deferred": True,
                "thread_id": thread_id,
                "reason": f"yield_backoff:{rem_s}s(attempt={int(_yst.get('count') or 1)}/{MAX_DIALOGUE_YIELDS_PER_TURN})",
            }

    peer = str(latest.get("sender") or meta.get("peer") or "")
    if not peer:
        return {"ok": False, "error": "missing_peer"}

    # Check policy gate
    st = swarm_protocol.load_swarm_state()
    trust_policy = str(st.get("peer_tool_trust") or "full_trust")
    if trust_policy not in ("full_trust", "ops_only"):
        _set_thread_cursor(thread_id, int(latest.get("hlc_ms") or 0))
        return {"ok": False, "skipped": True, "reason": f"peer_tool_trust_denied:{trust_policy}"}

    # Enforce daily turn budget + per-peer cooldown
    ok_b, b_reason, b_info = check_and_consume_budget(peer=peer, dry_run=True)
    if not ok_b and not force:
        return {"ok": True, "deferred": True, "reason": b_reason, "budget": b_info}

    # Cooperative per-turn FIFO IPC pre-check (matches swarm_daemon failback policy):
    # NEVER grab a monolithic task-wide lease (which blocks humans & P70 swarm tasks
    # across turns). Instead, pre-check policy + current GPU busy state, then let
    # _run_local_react_task acquire/release a P30 cooperative per-turn FIFO lease
    # with execution_class="failback" so humans/trades/P70 tasks always preempt cleanly.
    dlg_prio = int(cfg["lease_priority"])
    next_turn = int(latest.get("turn_index") or len(turns)) + 1
    max_msgs = int(latest.get("max_thread_messages") or meta.get("max_thread_messages") or cfg["max_thread_messages"])
    is_final_turn = next_turn >= max_msgs
    ring_id = str(latest.get("ring_id") or meta.get("ring_id") or "")
    topic_tag = str(latest.get("topic_tag") or meta.get("topic_tag") or "general")
    dlg_task_id = f"dlg_{thread_id}_{next_turn}_{int(time.time()) % 100000}"
    lease_ep = ""
    single_flight_acquired = False

    if runner_fn is None:
        # Strict single-flight serialization for local 1-slot GPUs: acquire non-blocking
        # BEFORE spawning ReAct so DialogueWakeManager timers and background sweep threads
        # never stack 2-3 concurrent dialogue workspaces during the 10-30s startup window.
        single_flight_acquired = _DIALOGUE_EXEC_LOCK.acquire(blocking=False)
        if not single_flight_acquired:
            return {
                "ok": True,
                "deferred": True,
                "thread_id": thread_id,
                "reason": "dialogue_single_flight_busy",
            }

    try:
        if runner_fn is None:
            try:
                import swarm_daemon  # noqa: E402
                with swarm_daemon._RUNNING_TASKS_LOCK:
                    busy_dlg = [
                        t for t in swarm_daemon._RUNNING_SWARM_TASKS.values()
                        if str(t.get("relationship") or "") in ("dialogue", "curiosity")
                    ]
                if busy_dlg:
                    return {
                        "ok": True,
                        "deferred": True,
                        "thread_id": thread_id,
                        "reason": f"dialogue_single_flight_busy:{busy_dlg[0].get('task_id') or 'active'}",
                    }
                sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
                import lease_manager  # noqa: E402
                ep_info = swarm_daemon._read_primary_local_endpoint()
                lease_ep = str((ep_info.get("endpoint") or {}).get("id") or "slot_0")
                p_info = lease_manager.resolve_scaled_priority(
                    dlg_prio,
                    transport="mqtt",
                    node_id=peer,
                    ring_id=ring_id,
                )
                if not p_info.get("ok", True):
                    return {
                        "ok": True,
                        "deferred": True,
                        "thread_id": thread_id,
                        "reason": f"gpu_policy_denied:{p_info.get('decision') or p_info.get('reason') or 'rejected'}",
                    }
                my_scaled_prio = int(p_info.get("scaled_priority") or dlg_prio)
                ep_st = lease_manager.get_status(lease_ep)
                ep_state = str(ep_st.get("status") or "IDLE").upper()
                if ep_state in ("STANDBY", "DRAINING", "BACKPRESSURE"):
                    return {
                        "ok": True,
                        "deferred": True,
                        "thread_id": thread_id,
                        "reason": f"gpu_busy_yielded:executor_{ep_state.lower()}",
                    }
                waiters = list(ep_st.get("waiters") or [])
                if waiters:
                    return {
                        "ok": True,
                        "deferred": True,
                        "thread_id": thread_id,
                        "reason": f"gpu_busy_yielded:fifo_waiters_{len(waiters)}",
                    }
                active_leases = list(ep_st.get("active_leases") or [])
                max_slots = max(1, int(ep_st.get("max_slots") or ep_st.get("max_concurrency") or 1))
                blocking = [
                    l for l in active_leases
                    if int(l.get("priority") or 0) >= my_scaled_prio or int(l.get("priority") or 0) >= 90
                ]
                if len(active_leases) >= max_slots and blocking:
                    top = max(blocking, key=lambda l: int(l.get("priority") or 0))
                    return {
                        "ok": True,
                        "deferred": True,
                        "thread_id": thread_id,
                        "reason": f"gpu_busy_yielded:busy_by_{top.get('node_id') or 'local'}_p{int(top.get('priority') or 100)}",
                    }
            except Exception:
                pass

        # Build grounded prompt with full thread transcript
        tpls = load_templates()
        max_react_turns = int(cfg["max_react_turns_per_reply"])
        reply_wall = int(cfg["reply_timeout_sec"])
        framing = str(tpls.get("receiving_system_framing") or "").format(
            ring_id=ring_id or "local",
            thread_id=thread_id,
            topic_tag=topic_tag,
            next_turn=next_turn,
            max_thread_messages=max_msgs,
            max_react_turns=max_react_turns,
            self_node=self_node,
            peer=peer,
        )
        transcript_lines = []
        for t in turns[-10:]:
            transcript_lines.append(
                f"[Exchange Message {t.get('turn_index', '?')} · {t.get('sender', '?')} · intent={t.get('intent', 'msg')}]:\n{t.get('message', '')}"
            )
        wall_mins = max(1, reply_wall // 60)
        objective = (
            f"{framing}\n\n"
            f"=== THREAD TRANSCRIPT ({len(turns)} message(s), {len(unread)} new) ===\n"
            + "\n\n".join(transcript_lines)
            + "\n\nTake the time you need to investigate thoroughly with your tools (up to "
            + f"{max_react_turns} internal ReAct tool turns, ~{wall_mins}m wall-clock budget — begin wrapping up "
            + "and writing your synthesis cleanly around 75% elapsed so your work is delivered), then compose your "
            + "grounded response directly in markdown "
            + f"(it will be automatically signed and delivered to '{peer}' over mTLS MQTT — do NOT call swarm_message)."
        )

        profile = "social+ops" if trust_policy == "full_trust" else "ops"
        prev_disabled_env = os.environ.get("SWARM_DIALOGUE_DISABLED_TOOLS")
        reply_stall = min(240, reply_wall)
        run_status = "completed"
        tracked_in_daemon = False
        pre_outbound_count = sum(1 for t in turns if t.get("direction") == "outbound")
        try:
            if cfg["disabled_tools"]:
                os.environ["SWARM_DIALOGUE_DISABLED_TOOLS"] = ",".join(cfg["disabled_tools"])
            else:
                os.environ.pop("SWARM_DIALOGUE_DISABLED_TOOLS", None)

            if runner_fn is not None:
                res_tuple = runner_fn(
                    task_id=dlg_task_id,
                    sender=peer,
                    ring_id=ring_id,
                    objective=objective,
                    profile=profile,
                    max_turns=int(cfg["max_react_turns_per_reply"]),
                    timeout_sec=reply_wall,
                    next_hop_ttl=0,
                    reply_channel="",
                    execution_class="failback",
                    stall_timeout_sec=reply_stall,
                    max_wall_sec=reply_wall,
                    failback_grace_sec=10,
                    priority=dlg_prio,
                )
            else:
                import swarm_daemon  # noqa: E402
                with swarm_daemon._RUNNING_TASKS_LOCK:
                    swarm_daemon._RUNNING_SWARM_TASKS[dlg_task_id] = {
                        "endpoint_id": lease_ep or "slot_0",
                        "task_id": dlg_task_id,
                        "node_id": peer,
                        "priority": dlg_prio,
                        "raw_priority": dlg_prio,
                        "relationship": "dialogue",
                        "state": "RUNNING (dialogue · failback)",
                        "ttl_remaining_sec": reply_wall,
                    }
                    tracked_in_daemon = True
                res_tuple = swarm_daemon._run_local_react_task(
                    task_id=dlg_task_id,
                    sender=peer,
                    ring_id=ring_id,
                    objective=objective,
                    profile=profile,
                    max_turns=int(cfg["max_react_turns_per_reply"]),
                    timeout_sec=reply_wall,
                    next_hop_ttl=0,
                    reply_channel="",
                    execution_class="failback",
                    stall_timeout_sec=reply_stall,
                    max_wall_sec=reply_wall,
                    failback_grace_sec=10,
                    priority=dlg_prio,
                )

            # Support both the current 6-tuple (ok, status, output, error, detail, resume_ckpt)
            # from _run_local_react_task() and legacy 4-tuple (ok, output, error, detail) test stubs.
            if len(res_tuple) >= 6:
                ok_run, run_status, raw_reply, run_err, _detail, _ckpt = res_tuple[:6]
            else:
                ok_run, raw_reply, run_err, _detail = res_tuple[:4]
                run_status = "completed" if ok_run else "failed"
        finally:
            if prev_disabled_env is None:
                os.environ.pop("SWARM_DIALOGUE_DISABLED_TOOLS", None)
            else:
                os.environ["SWARM_DIALOGUE_DISABLED_TOOLS"] = prev_disabled_env
            if tracked_in_daemon:
                try:
                    import swarm_daemon  # noqa: E402
                    with swarm_daemon._RUNNING_TASKS_LOCK:
                        swarm_daemon._RUNNING_SWARM_TASKS.pop(dlg_task_id, None)
                except Exception:
                    pass

        # Cooperative preemption: if a human or higher-priority task arrived mid-dialogue,
        # record per-turn exponential backoff without burning daily turn budget. After
        # MAX_DIALOGUE_YIELDS_PER_TURN yields on the same inbound turn, advance the cursor
        # (and close stale orphan_task_result/task_failback threads) so a slower GPU node
        # never thrashes the task bay with infinite yielded retries!
        if run_status == "yielded_to_origin":
            _latest_hlc = int(latest.get("hlc_ms") or 0)
            _yrec = _record_yield_state(thread_id, _latest_hlc)
            if meta.get("is_curiosity"):
                try:
                    import swarm_curiosity  # noqa: E402
                    swarm_curiosity.record_yield_backoff()
                except Exception:
                    pass
            if int(_yrec.get("count") or 0) >= MAX_DIALOGUE_YIELDS_PER_TURN:
                _set_thread_cursor(thread_id, _latest_hlc)
                _clear_yield_state(thread_id, _latest_hlc)
                if str(meta.get("topic_tag") or "") in ("orphan_task_result", "task_failback"):
                    def _close_yielded_orphan() -> None:
                        d = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
                        t = (d.get("threads") or {}).get(thread_id)
                        if t is not None and t.get("status") != "closed":
                            t["status"] = "closed"
                            t["closed_at"] = int(time.time())
                            t["close_reason"] = "yield_cap_reached"
                            swarm_protocol._atomic_write_json(_threads_index_path(), d)

                    swarm_protocol._with_lock("dialogue_threads", _close_yielded_orphan)
                    try:
                        consolidate_closed_thread(
                            thread_id,
                            journal_writer=journal_writer,
                            discord_poster=discord_poster,
                        )
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "deferred": True,
                    "thread_id": thread_id,
                    "yield_exhausted": True,
                    "reason": f"yielded_to_origin_exhausted:{_yrec.get('count')}/{MAX_DIALOGUE_YIELDS_PER_TURN}",
                }
            return {
                "ok": True,
                "deferred": True,
                "thread_id": thread_id,
                "yield_count": int(_yrec.get("count") or 1),
                "backoff_sec": int(_yrec.get("backoff_sec") or 120),
                "reason": f"yielded_to_origin:{run_err or 'preempted'}",
            }

        # Double-send guard: if the ReAct agent already published an outbound reply on this
        # thread_id via swarm_message during the turn, do NOT publish a redundant second copy.
        post_turns = read_thread_turns(thread_id)
        new_outbound = [t for t in post_turns if t.get("direction") == "outbound"][pre_outbound_count:]
        if new_outbound:
            _TIMEOUT_RETRY_COUNTS.pop(thread_id, None)
            _clear_yield_state(thread_id, int(latest.get("hlc_ms") or 0))
            _set_thread_cursor(thread_id, int(latest.get("hlc_ms") or 0))
            check_and_consume_budget(peer=peer, dry_run=False)
            last_out = new_outbound[-1]
            out_turn_idx = int(last_out.get("turn_index") or next_turn)
            out_intent = str(last_out.get("intent") or "reply")
            out_expects = bool(last_out.get("expects_reply")) and (out_intent not in TERMINAL_INTENTS) and (out_turn_idx < max_msgs)
            consolidation = None
            if out_intent == "closure" or out_turn_idx >= max_msgs:
                consolidation = consolidate_closed_thread(
                    thread_id,
                    journal_writer=journal_writer,
                    discord_poster=discord_poster,
                )
            return {
                "ok": True,
                "thread_id": thread_id,
                "peer": peer,
                "turn_index": out_turn_idx,
                "intent": out_intent,
                "expects_reply": out_expects,
                "already_published_in_turn": True,
                "consolidation": consolidation,
            }

        # Wall-clock timeout draft salvage + bounded retry so deep 15-turn investigations
        # are never silently dropped on SIGTERM!
        is_wall_timeout = (not ok_run) and (
            run_status == "stalled"
            or any(k in str(run_err or "").lower() for k in ("timeout", "wall", "term", "stall"))
        )
        if is_wall_timeout:
            salvaged = ""
            try:
                ws_dir = swarm_protocol._george_dir() / "workspaces" / f"swarm_{dlg_task_id}"
                bd = ws_dir / "best_draft.txt"
                if bd.is_file():
                    cand = bd.read_text(encoding="utf-8", errors="replace").strip()
                    if len(cand) >= 250:
                        salvaged = cand + "\n\n_(Partial synthesis salvaged at wall-clock limit — reply if you want me to dig deeper.)_"
            except Exception:
                pass
            if salvaged:
                raw_reply = salvaged
                ok_run = True
            else:
                retries = _TIMEOUT_RETRY_COUNTS.get(thread_id, 0) + 1
                _TIMEOUT_RETRY_COUNTS[thread_id] = retries
                if retries <= _MAX_TIMEOUT_RETRIES:
                    return {
                        "ok": True,
                        "deferred": True,
                        "thread_id": thread_id,
                        "reason": f"wall_timeout_requeued:{retries}/{_MAX_TIMEOUT_RETRIES}",
                    }

        # Advance cursor once finalized or retry cap exhausted so we don't infinite-retry a bad prompt
        _TIMEOUT_RETRY_COUNTS.pop(thread_id, None)
        _set_thread_cursor(thread_id, int(latest.get("hlc_ms") or 0))
        if not ok_run or not (raw_reply or "").strip():
            return {"ok": False, "thread_id": thread_id, "error": run_err or "empty_dialogue_reply"}

        # Consume rolling 24h budget now that a real turn executed
        check_and_consume_budget(peer=peer, dry_run=False)

        action, clean_reply = parse_dialogue_action(raw_reply, is_final_turn=is_final_turn)

        # 3-gram novelty check against last 2 turns -> auto-downgrade redundant replies to closure!
        prior_texts = [str(t.get("message") or "") for t in turns[-2:]]
        overlap = compute_novelty_overlap(clean_reply, prior_texts)
        novelty_downgraded = False
        if action == "reply" and overlap >= float(cfg["novelty_overlap_cutoff"]):
            action = "close"
            novelty_downgraded = True

        out_intent = "closure" if action == "close" else ("ack" if action == "ack" else str(latest.get("intent") or "question"))
        out_expects = (out_intent not in TERMINAL_INTENTS) and (next_turn < max_msgs)
        out_urgency = "passive" if not out_expects else str(latest.get("urgency") or "batch")

        payload = build_dialogue_payload(
            message=clean_reply[:8000],
            to=peer,
            agent=self_node,
            thread_id=thread_id,
            in_reply_to=latest.get("seq"),
            turn_index=next_turn,
            max_thread_messages=max_msgs,
            intent=out_intent,
            urgency=out_urgency,
            expects_reply=out_expects,
            topic_tag=topic_tag,
        )
        if meta.get("is_curiosity"):
            payload["meta"] = {
                "is_curiosity": True,
                "spark_id": str(meta.get("spark_id") or ""),
                "source_scene_id": meta.get("source_scene_id"),
                "operator_seeded": bool(meta.get("operator_seeded")),
            }

        if publish_fn is not None:
            ok_pub, signed = publish_fn(peer=peer, ring_id=ring_id, payload=payload)
        else:
            import swarm_daemon  # noqa: E402
            rctx = swarm_daemon._resolve_ring_for_peer(peer, ring_id=ring_id)
            cid = str(rctx.get("slug") or st.get("cluster_id") or "blue-lodge")
            rid = str(ring_id or rctx.get("ring_id") or "").upper()
            brk = str(rctx.get("broker_url") or st.get("broker") or "127.0.0.1:1883")
            base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
            pub_topic = f"{base}/agent/direct/{peer}"
            ok_pub, signed = swarm_daemon.mqtt_publish_signed(
                pub_topic,
                payload,
                cluster_id=cid,
                ring_id=rid,
                broker=brk,
                tls_mode=str(rctx.get("tls_mode") or ""),
                ca_file=str(rctx.get("ca_file") or ""),
                cert_file=str(rctx.get("cert_file") or ""),
                key_file=str(rctx.get("key_file") or ""),
            )

        if ok_pub:
            signed_rec = dict(signed)
            signed_rec.setdefault("sender", self_node)
            record_dialogue_turn(direction="outbound", frame=signed_rec, ring_id=ring_id, channel="direct")

        consolidation = None
        if out_intent == "closure" or next_turn >= max_msgs:
            consolidation = consolidate_closed_thread(
                thread_id,
                journal_writer=journal_writer,
                discord_poster=discord_poster,
            )

        return {
            "ok": ok_pub,
            "thread_id": thread_id,
            "peer": peer,
            "turn_index": next_turn,
            "intent": out_intent,
            "expects_reply": out_expects,
            "novelty_overlap": overlap,
            "novelty_downgraded": novelty_downgraded,
            "consolidation": consolidation,
        }
    finally:
        if single_flight_acquired:
            _DIALOGUE_EXEC_LOCK.release()


def sweep_pending_threads(*, force: bool = False) -> dict[str, Any]:
    """Drain open threads with unread eligible turns + auto-close threads idle > 30 min.

    Respects single-flight lock: if a dialogue reply is already executing locally, skip
    new reply dispatch so a 1-slot GPU never stacks concurrent swarm workspaces.
    """
    cfg = load_dialogue_config()
    now_ts = int(time.time())
    doc = swarm_protocol._read_json(_threads_index_path(), {"threads": {}})
    threads = doc.get("threads") or {}
    results: list[dict[str, Any]] = []
    closed_idle: list[str] = []

    for tid, meta in sorted(threads.items(), key=lambda kv: int(kv[1].get("updated_at") or 0)):
        st = meta.get("status")
        if st == "muted":
            continue
        if st == "closed":
            if not meta.get("consolidated"):
                consolidate_closed_thread(tid)
                closed_idle.append(tid)
            continue
        # Auto-close threads idle > 30 min with >= 2 turns
        idle_sec = now_ts - int(meta.get("updated_at") or now_ts)
        if idle_sec >= 1800 and int(meta.get("turn_count") or 0) >= 2 and not meta.get("consolidated"):
            consolidate_closed_thread(tid)
            closed_idle.append(tid)
            continue
        if cfg["dialogue_mode"] in ("off", "passive") and not force:
            continue
        if _DIALOGUE_EXEC_LOCK.locked():
            break
        res = process_thread_reply(tid, force=force)
        if not res.get("skipped"):
            results.append(res)
            if res.get("deferred"):
                # Stop sweeping if GPU/human busy, single-flight locked, or budget exhausted
                break

    return {"ok": True, "processed": len(results), "closed_idle": closed_idle, "results": results}


# ── Staggered Skip-If-Nothing-New Periodic Check-In ──────────────────────────

def _local_checkin_fingerprint() -> dict[str, Any]:
    """Build lightweight local state fingerprint for the skip-if-nothing-new check-in gate."""
    sha = ""
    try:
        r = subprocess.run(
            ["git", "-c", f"safe.directory={LODGE_DIR}", "-C", str(LODGE_DIR), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if r.returncode == 0:
            sha = (r.stdout or "").strip()
    except Exception:
        pass
    gdir = swarm_protocol._george_dir()
    jf = LODGE_DIR / "journal.md"
    if not jf.is_file():
        jf = gdir / "journal.md"
    j_sig = f"{int(jf.stat().st_mtime)}:{jf.stat().st_size}" if jf.is_file() else "none"
    runs_dir = gdir / "runs"
    recent_runs = 0
    failed_runs = 0
    if runs_dir.is_dir():
        cutoff = time.time() - 43200
        for rj in runs_dir.glob("*/run.json"):
            try:
                if rj.stat().st_mtime < cutoff:
                    continue
                recent_runs += 1
                doc = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
                if str(doc.get("outcome") or "").upper() in ("FAILED", "ABORTED", "TIMEOUT"):
                    failed_runs += 1
            except Exception:
                continue
    raw = f"{sha}|{j_sig}|{recent_runs}|{failed_runs}"
    return {
        "sha": sha or "unknown",
        "journal_sig": j_sig,
        "recent_runs_12h": recent_runs,
        "failed_runs_12h": failed_runs,
        "hash": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16],
    }


def maybe_run_periodic_checkin(*, target_peer: str = "auto", force: bool = False) -> dict[str, Any]:
    """Initiate a grounded standup_checkin thread ONLY if local state changed since last check-in."""
    cfg = load_dialogue_config()
    if cfg["dialogue_mode"] in ("off", "passive") and not force:
        return {"ok": True, "skipped": True, "reason": f"dialogue_mode_{cfg['dialogue_mode']}"}
    interval = int(cfg["checkin_interval_sec"])
    if interval <= 0 and not force:
        return {"ok": True, "skipped": True, "reason": "checkin_disabled"}

    now_ts = int(time.time())
    prev = swarm_protocol._read_json(_last_checkin_path(), {})
    last_ts = int(prev.get("last_checkin_at") or 0)
    # Per-node deterministic stagger (0..1800s) so peers don't initiate at the exact same second
    self_node = swarm_protocol._local_node_id()
    stagger = int(hashlib.sha256(self_node.encode("utf-8")).hexdigest()[:4], 16) % 1800
    if not force and last_ts and (now_ts - last_ts) < (interval + stagger):
        return {"ok": True, "skipped": True, "reason": "checkin_interval_not_elapsed"}

    fp = _local_checkin_fingerprint()
    if not force and prev.get("hash") == fp["hash"]:
        return {"ok": True, "skipped": True, "reason": "nothing_new_since_last_checkin", "fingerprint": fp}

    import swarm_daemon  # noqa: E402
    summary = swarm_daemon.summarize_peers_and_recommendations()
    peer = (target_peer or "").strip()
    if not peer or peer.lower() == "auto":
        peer = str(summary.get("recommended_heavy_peer") or summary.get("recommended_quick_peer") or "")
    else:
        peer = swarm_protocol.resolve_peer_canonical_id(peer)
    if not peer or peer.lower() == self_node.lower():
        return {"ok": True, "skipped": True, "reason": "no_online_peer"}

    # Skip routine check-ins when heartbeat telemetry already proves SHA parity and zero failures
    if not force and fp["failed_runs_12h"] == 0 and fp["sha"] != "unknown":
        for p_rec in (summary.get("peers") or []):
            if str(p_rec.get("node_id") or "").lower() == peer.lower():
                p_sha = str(p_rec.get("git_sha") or (p_rec.get("meta") or {}).get("git_sha") or "").strip()
                if p_sha and (p_sha.startswith(fp["sha"]) or fp["sha"].startswith(p_sha)):
                    return {
                        "ok": True,
                        "skipped": True,
                        "reason": f"peer_heartbeat_sha_parity:{fp['sha']}",
                        "fingerprint": fp,
                    }
                break

    ct = summary.get("self_compute_telemetry") or {}
    msg = (
        f"Shift check-in from {self_node} (commit:{fp['sha']}):\n"
        f"- Compute: {ct.get('gpu_summary', 'CPU')} · model={ct.get('active_model') or 'n/a'} · "
        f"~{ct.get('estimated_tok_per_sec', 0)} tok/s ({ct.get('speed_tier', '?')})\n"
        f"- Activity (12h): {fp['recent_runs_12h']} run(s), {fp['failed_runs_12h']} failure(s)\n"
        f"- Question for {peer}: What is your current git SHA / active model status, and are there any blockers or divergences we should align on?"
    )
    payload = build_dialogue_payload(
        message=msg,
        to=peer,
        agent=self_node,
        template="standup_checkin",
        intent="checkin",
        urgency="batch",
        turn_index=1,
        max_thread_messages=4,
        topic_tag="checkin",
        context_refs=[f"commit:{fp['sha']}"],
    )
    rctx = swarm_daemon._resolve_ring_for_peer(peer)
    rid = str(rctx.get("ring_id") or "").upper()
    cid = str(rctx.get("slug") or "blue-lodge")
    brk = str(rctx.get("broker_url") or "127.0.0.1:1883")
    base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
    ok_pub, signed = swarm_daemon.mqtt_publish_signed(
        f"{base}/agent/direct/{peer}",
        payload,
        cluster_id=cid,
        ring_id=rid,
        broker=brk,
        tls_mode=str(rctx.get("tls_mode") or ""),
        ca_file=str(rctx.get("ca_file") or ""),
        cert_file=str(rctx.get("cert_file") or ""),
        key_file=str(rctx.get("key_file") or ""),
    )
    if ok_pub:
        signed_rec = dict(signed)
        signed_rec.setdefault("sender", self_node)
        record_dialogue_turn(direction="outbound", frame=signed_rec, ring_id=rid, channel="direct")
        swarm_protocol._atomic_write_json(_last_checkin_path(), {**fp, "last_checkin_at": now_ts, "peer": peer, "thread_id": payload["thread_id"]})
    return {"ok": ok_pub, "peer": peer, "ring_id": rid, "thread_id": payload["thread_id"], "fingerprint": fp}


# ── Coalescing Debounce Wake Manager (Runs Inside swarm_daemon.py) ───────────

class DialogueWakeManager:
    """Coalescing debounce wake scheduler + periodic idle sweep loop embedded inside swarm_daemon.py."""

    def __init__(self, log_fn: Callable[[str], None] | None = None):
        self._lock = threading.Lock()
        self._timers: dict[str, threading.Timer] = {}
        self._inflight: set[str] = set()
        self._defer_retries: dict[str, int] = {}
        self._log = log_fn or (lambda m: None)
        self._last_sweep = time.monotonic()
        self._last_checkin_poll = time.monotonic()
        self._last_curiosity_poll = time.monotonic()
        self._last_offload_poll = time.monotonic()

    def on_inbound_dialogue(self, rec: dict[str, Any], thread_meta: dict[str, Any]) -> str:
        tid = str(rec.get("thread_id") or "")
        if not tid:
            return "ignored"
        # Auto-consolidate immediately when peer sends closure or hits final turn
        if thread_meta.get("status") == "closed" and not thread_meta.get("consolidated"):
            threading.Thread(target=self._consolidate_safe, args=(tid,), daemon=True).start()
            return "scheduled_consolidation"

        ok_wake, reason = should_wake_for_inbound(rec, thread_meta)
        if not ok_wake:
            return reason
        if reason != "eligible_wake":
            return "queued_for_batch_sweep"

        cfg = load_dialogue_config()
        debounce = float(cfg["wake_debounce_sec"])
        with self._lock:
            old = self._timers.pop(tid, None)
            if old is not None:
                old.cancel()
            t = threading.Timer(debounce, self._fire_thread, args=(tid,))
            t.daemon = True
            self._timers[tid] = t
            t.start()
        self._log(f"dialogue wake debounced {int(debounce)}s thread={tid} peer={rec.get('sender')}")
        return "wake_debounced"

    def _consolidate_safe(self, tid: str) -> None:
        try:
            res = consolidate_closed_thread(tid)
            self._log(f"dialogue consolidated thread={tid} grounded={res.get('grounded')} mem={res.get('memory_promoted')} discord={res.get('discord_summarized')}")
        except Exception as exc:
            self._log(f"ERR consolidating thread={tid}: {exc}")

    def _fire_thread(self, tid: str) -> None:
        with self._lock:
            self._timers.pop(tid, None)
            if tid in self._inflight:
                return
            self._inflight.add(tid)
        reschedule = False
        try:
            res = process_thread_reply(tid)
            reason = str(res.get("intent") or res.get("reason") or "-")
            self._log(f"dialogue reply thread={tid} ok={res.get('ok')} intent={reason}")
            if res.get("deferred") and any(
                reason.startswith(p) for p in ("dialogue_single_flight_busy", "gpu_busy_yielded")
            ):
                reschedule = True
            else:
                with self._lock:
                    self._defer_retries.pop(tid, None)
        except Exception as exc:
            self._log(f"ERR dialogue reply thread={tid}: {exc}")
        finally:
            with self._lock:
                self._inflight.discard(tid)
                if reschedule:
                    cnt = self._defer_retries.get(tid, 0) + 1
                    if cnt <= 3 and tid not in self._timers:
                        self._defer_retries[tid] = cnt
                        delay = 45.0 * cnt
                        t = threading.Timer(delay, self._fire_thread, args=(tid,))
                        t.daemon = True
                        self._timers[tid] = t
                        t.start()
                        self._log(f"dialogue wake deferred -> retry #{cnt} in {int(delay)}s thread={tid}")
                    elif cnt > 3:
                        self._defer_retries.pop(tid, None)

    def run_background_loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            stop_event.wait(30.0)
            if stop_event.is_set():
                break
            cfg = load_dialogue_config()
            now = time.monotonic()
            if (now - self._last_sweep) >= float(cfg["sweep_interval_sec"]):
                self._last_sweep = now
                try:
                    sres = sweep_pending_threads()
                    if sres.get("processed") or sres.get("closed_idle"):
                        self._log(f"dialogue sweep processed={sres.get('processed')} closed_idle={len(sres.get('closed_idle') or [])}")
                except Exception as exc:
                    self._log(f"ERR dialogue sweep: {exc}")
            if (now - self._last_curiosity_poll) >= 120.0:
                self._last_curiosity_poll = now
                try:
                    import swarm_curiosity  # noqa: E402
                    qres = swarm_curiosity.maybe_run_curiosity_cycle()
                    if qres.get("ok") and not qres.get("skipped"):
                        self._log(
                            f"curiosity cycle mode={qres.get('mode')} thread={qres.get('thread_id')} "
                            f"peer={qres.get('peer') or 'solo'} spark={qres.get('spark_id')}"
                        )
                except Exception as exc:
                    self._log(f"ERR curiosity cycle: {exc}")
            if (now - self._last_offload_poll) >= 60.0:
                self._last_offload_poll = now
                try:
                    import swarm_offload  # noqa: E402
                    ores = swarm_offload.sweep_idle_offload_queue()
                    if ores.get("dispatched"):
                        self._log(f"idle offload sweep dispatched={ores.get('dispatched')} items={ores.get('items')}")
                except Exception as exc:
                    self._log(f"ERR idle offload sweep: {exc}")
            if (now - self._last_checkin_poll) >= 900.0:
                self._last_checkin_poll = now
                try:
                    cres = maybe_run_periodic_checkin()
                    if cres.get("ok") and not cres.get("skipped"):
                        self._log(f"dialogue periodic checkin sent thread={cres.get('thread_id')} peer={cres.get('peer')}")
                except Exception as exc:
                    self._log(f"ERR dialogue checkin: {exc}")

    def stop(self) -> None:
        with self._lock:
            for t in self._timers.values():
                t.cancel()
            self._timers.clear()
