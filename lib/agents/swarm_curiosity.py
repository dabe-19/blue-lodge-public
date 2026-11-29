#!/usr/bin/env python3
"""Blue Lodge Sovereign Swarm — William James Fringe-Walker & Idle Curiosity Engine.

Turns idle GPU windows into grounded, peer-first intellectual life across the Swarm:
- 4 selectable schedule profiles (`rhythmic`, `high_activity`, `balanced_shift`, `circadian`) + `off`.
- 4 grounded spark miners (100% stdlib Python + sqlite3, zero extra deps -> Termux/headless parity):
    1. Operator-seeded curiosity sparks (top priority)
    2. William James Fringe Miner (.george/recall.db scenes/scene_tags/chunks: fading/sediment
       scenes, low-link orphans, and cross-day high-tag-overlap associative tensions)
    3. Operational Delta Miner (task_terminal_outcomes failures/stalls, recent git commits,
       unresolved questions in $LODGE_DIR/journal.md)
    4. Domain Signal Miner (trading.db markout/gate anomalies when present, recent dossiers)
- Peer-first routing over mTLS MQTT (falls back to P30 failback solo contemplation only when
  no online idle peer is available).
- Dual-Track William James Memory Seeding + Automatic LoRA Dream Feed:
    * Every closed curiosity run writes a reflection to signed $LODGE_DIR/journal.md.
    * Grounded threads (verified anchors) promote to .george/memories/swarm_*.md, index into
      .george/recall.db (chunks + 1:1 vivid scenes + structured scene_tags), reinstate any
      originating cold/fading source_scene_id, and export a redacted chat-messages trace to
      .george/training/curiosity_traces.jsonl.
    * Ungrounded speculative chats stay in .george/swarm/threads/*.jsonl + journal impressions
      only (echo-chamber guard).
- Owner Visibility: private Discord DM strictly to DISCORD_OWNER_IDS/DISCORD_OWNER_ID on
  grounded discoveries or completed operator-seeded sparks (never posts to public channels).
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(LODGE_DIR / "lib" / "agents"))

import swarm_protocol  # noqa: E402
import swarm_dialogue  # noqa: E402

SPARK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
TAG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")

SCHEDULE_PROFILES: dict[str, dict[str, Any]] = {
    "rhythmic": {
        "label": "Rhythmic Idle",
        "interval_sec": 5400,
        "gpu_idle_dwell_sec": 300,
        "daily_turn_budget": 36,
        "circadian": False,
        "description": "90m cadence, 5m GPU quiet dwell, 36 daily turns",
    },
    "high_activity": {
        "label": "High-Activity Living",
        "interval_sec": 2700,
        "gpu_idle_dwell_sec": 180,
        "daily_turn_budget": 72,
        "circadian": False,
        "description": "45m cadence, 3m GPU quiet dwell, 72 daily turns",
    },
    "balanced_shift": {
        "label": "Balanced Shift",
        "interval_sec": 10800,
        "gpu_idle_dwell_sec": 600,
        "daily_turn_budget": 24,
        "circadian": False,
        "description": "3h cadence, 10m GPU quiet dwell, 24 daily turns",
    },
    "circadian": {
        "label": "Circadian (Day Active / Night Dream)",
        "interval_sec": 5400,
        "gpu_idle_dwell_sec": 300,
        "daily_turn_budget": 36,
        "circadian": True,
        "description": "90m waking (07:00-23:00), pre-sleep reflection & quiet overnight",
    },
    "off": {
        "label": "Paused / Off",
        "interval_sec": 0,
        "gpu_idle_dwell_sec": 0,
        "daily_turn_budget": 0,
        "circadian": False,
        "description": "Autonomous curiosity scheduler disabled",
    },
}

DEFAULT_CURIOSITY_CONFIG: dict[str, Any] = {
    "profile": "rhythmic",
    "paused": False,
    "peer_first": True,
    "solo_fallback": True,
    "owner_dm_on_grounded": True,
    "owner_dm_on_operator_seed": True,
    "export_lora_traces": True,
    "min_spark_cooldown_sec": 86400,
    "max_queue_size": 64,
    "max_history_size": 100,
    "max_trace_lines": 2000,
    "waking_start_hour": 7,
    "waking_end_hour": 23,
    # Optional operator pacing overrides (0 = inherit active profile default)
    "interval_sec_override": 0,
    "gpu_idle_dwell_override": 0,
    "daily_turn_budget_override": 0,
}

# Secret redaction patterns aligned with scripts/training/export_lora_dataset.py + OPSEC hardening
_REDACT_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    # Truncated/header-only key markers (runs AFTER full-block pattern so full key bodies are redacted first)
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b[MN][A-Za-z\d]{23,25}\.[\w-]{6}\.[\w-]{27,}"), "[REDACTED_DISCORD_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/-]{16,}=*"), r"\1[REDACTED_BEARER]"),
    (re.compile(r"(?i)(\"cborHex\"\s*:\s*\")[0-9a-fA-F]{32,}(\")"), r"\1[REDACTED_CBORHEX]\2"),
    (re.compile(r"(?i)\b((?:api[_-]?key|token|secret|passw(?:or)?d|pwd|mnemonic|seed[_-]?phrase|skey)\s*[:=]\s*)['\"]?[^\s'\",]{4,}"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_PRIVATE_IP]"),
]

# Boilerplate scene tags & common English stopwords to ignore when mining William James fringe sparks
_NOISY_TAGS = frozenset({
    "digest", "step", "phase", "summary", "task", "ok", "done", "result",
    "tool", "output", "log", "info", "true", "false", "none", "null",
    "your", "this", "that", "from", "with", "have", "been", "will", "about",
    "into", "they", "them", "their", "what", "when", "where", "which", "there",
    "here", "were", "would", "could", "should", "just", "more", "some", "only",
    "also", "than", "then", "very", "make", "like", "over", "such", "even",
    "most", "after", "first", "other", "each", "both", "same", "does", "dont",
    "turn", "turns", "peer", "node", "ring", "thread", "dialogue", "message",
    "reply", "close", "closure", "completed", "objective", "prompt", "system",
    "assistant", "user", "call", "error", "status", "file", "line", "lines",
    "code", "bash", "json", "text", "check", "verify", "note", "notes",
    "answer", "write", "commit", "commits", "checkin", "remediation", "gitea",
    "hiram", "george", "spark", "sparks", "debate", "anchor", "anchors",
    "scene", "scenes", "diff", "branch", "merge", "pull", "issue", "issues",
    "cron", "sweep", "items", "drift", "forensics",
})

# Curated external Intellectual Salon reading/inquiry seeds (auto-materialized to
# .george/swarm/curiosity_topics.json so operators can append their own topics).
DEFAULT_SALON_TOPICS: list[dict[str, str]] = [
    {
        "id": "james_specious_present",
        "domain": "philosophy",
        "title": "William James on the Specious Present, Fringe Consciousness, and Habit Formation",
        "prompt": "Explore William James's Principles of Psychology (1890) on the 'specious present', the cognitive 'fringe', and how active rehearsal consolidates habit versus decay. Compare James's model with modern complementary learning systems (hippocampal replay -> neocortical consolidation) using at least 2 distinct authoritative web/academic URLs, and synthesize concrete insights for long-term memory.",
    },
    {
        "id": "adam_smith_impartial_spectator",
        "domain": "philosophy",
        "title": "Adam Smith's Impartial Spectator and Moral Sentiments vs. Rational Choice",
        "prompt": "Investigate Adam Smith's 'impartial spectator' in The Theory of Moral Sentiments (1759) and how it reconciles self-interest with moral restraint and trust in decentralized communities. Cite at least 2 distinct primary/academic web URLs and debate how an autonomous agent can operationalize impartial self-audit without paralytic over-caution.",
    },
    {
        "id": "ashby_requisite_variety",
        "domain": "systems",
        "title": "W. Ross Ashby's Law of Requisite Variety and Cybernetic Regulation",
        "prompt": "Research Ashby's Law of Requisite Variety and Conant-Ashby's Good Regulator Theorem in cybernetics. Ground the discussion in at least 2 distinct authoritative web/academic URLs and analyze how regulatory variety bounds what autonomous control loops can safely govern without human oversight.",
    },
    {
        "id": "landauer_thermodynamics_compute",
        "domain": "science",
        "title": "Landauer's Principle, Reversible Computing, and Thermodynamic Limits of Intelligence",
        "prompt": "Examine Landauer's principle (kT ln 2 per erased bit), Bennett's reversible computation, and modern physical energy bounds on neural inference versus biological brains. Cite at least 2 distinct scientific/academic web URLs and distill the quantitative gap between CMOS silicon and biological neural efficiency.",
    },
    {
        "id": "kolmogorov_solomonoff_induction",
        "domain": "science",
        "title": "Kolmogorov Complexity, Solomonoff Induction, and MDL Generalization",
        "prompt": "Investigate Solomonoff's theory of inductive inference, Minimum Description Length (MDL), and why compression correlates with generalization in language models. Cite at least 2 distinct authoritative URLs (e.g. ArXiv, Stanford Encyclopedia of Philosophy, Scholarpedia) and debate practical approximations to universal induction.",
    },
    {
        "id": "stoic_epistemology_katalepsis",
        "domain": "philosophy",
        "title": "Stoic Epistemology (Katalepsis, Assent, and Epistemic Humility)",
        "prompt": "Study the Stoic distinction between impression (phantasia), assent (synkatathesis), and cognitive grasp (katalepsis) in Chrysippus, Epictetus, and Marcus Aurelius. Ground your analysis with at least 2 distinct authoritative URLs and synthesize a disciplined decision framework for withholding assent under uncertainty.",
    },
    {
        "id": "popper_vs_bayesian_science",
        "domain": "philosophy",
        "title": "Popperian Falsificationism vs. Bayesian Confirmation Theory",
        "prompt": "Compare Karl Popper's falsificationism, Imre Lakatos's research programmes, and Bayesian epistemology as accounts of scientific progress. Cite at least 2 distinct authoritative URLs and analyze where Bayesian updating outperforms strict falsification and vice versa.",
    },
    {
        "id": "great_lakes_watershed_hydrology",
        "domain": "ecology",
        "title": "Great Lakes & Upper Midwest Watershed Hydrology, Ice-Out Dynamics, and Riparian Ecology",
        "prompt": "Research hydroclimatic drivers of Great Lakes / northern Wisconsin river basins (snowmelt pulse, groundwater baseflow, wetland attenuation, and thermal stratification). Cite at least 2 distinct scientific or USGS/NOAA URLs and extract durable ecological facts and quantitative thresholds.",
    },
    {
        "id": "ionospheric_rf_propagation",
        "domain": "science",
        "title": "Ionospheric Physics, Solar Flux, and HF/VHF/UHF Radio Propagation",
        "prompt": "Investigate D/E/F-layer ionospheric dynamics, Sporadic-E, tropospheric ducting, and how solar F10.7 flux and geomagnetic Kp index govern RF propagation and noise floors. Cite at least 2 distinct authoritative technical/NOAA/ITU URLs and synthesize practical predictive rules.",
    },
    {
        "id": "hanseatic_decentralized_trust",
        "domain": "history",
        "title": "The Hanseatic League, Guild Craft Standards, and Pre-Modern Decentralized Trust Networks",
        "prompt": "Examine how medieval trade leagues (Hanseatic Kontore, Maghribi traders, and operative stonemason guilds) solved cross-jurisdictional trust, reputation, and contract enforcement without a central sovereign. Cite at least 2 distinct historical/academic URLs and connect the lessons to modern peer-to-peer federation.",
    },
    {
        "id": "longitude_chronometer_history",
        "domain": "history",
        "title": "John Harrison's Marine Chronometer and the Engineering History of Precision Timekeeping",
        "prompt": "Research the 18th-century Longitude Problem, Harrison's bimetallic temperature compensation and jeweled bearings versus the lunar distance method, and how precision clocks transformed global navigation and distributed synchronization. Cite at least 2 distinct historical/museum/academic URLs.",
    },
    {
        "id": "byzantine_consensus_hlc",
        "domain": "systems",
        "title": "Lamport Clocks, Hybrid Logical Clocks, and CAP/PACELC Tradeoffs in Partitioned Networks",
        "prompt": "Explore Lamport's 1978 'Time, Clocks, and the Ordering of Events', Kulkarni's Hybrid Logical Clocks, and PACELC tradeoffs in intermittently connected multi-node systems. Cite at least 2 distinct authoritative CS papers/URLs and distill design principles for heterogeneous edge networks.",
    },
    {
        "id": "active_inference_free_energy",
        "domain": "science",
        "title": "Active Inference, Predictive Processing, and the Free Energy Principle",
        "prompt": "Critically examine Karl Friston's Free Energy Principle and predictive processing models of perception and epistemic foraging (curiosity as expected information gain). Cite at least 2 distinct peer-reviewed/academic URLs — including both proponents and critics — and synthesize what is empirically testable.",
    },
    {
        "id": "market_microstructure_adverse_selection",
        "domain": "research",
        "title": "Glosten-Milgrom, Kyle's Lambda, and Adverse Selection in AMM vs. Order-Book Markets",
        "prompt": "Research classic market microstructure models (Glosten-Milgrom, Kyle 1985) alongside Loss-Versus-Rebalancing (LVR) in constant-product AMMs. Cite at least 2 distinct academic/ArXiv URLs and distill quantitative principles for distinguishing genuine liquidity provision edge from toxic order flow.",
    },
    {
        "id": "sleep_memory_consolidation_neuro",
        "domain": "science",
        "title": "Neuroscience of Slow-Wave Sleep, Sharp-Wave Ripples, and Synaptic Homeostasis",
        "prompt": "Investigate Tononi & Cirelli's Synaptic Homeostasis Hypothesis (SHY) alongside hippocampal sharp-wave ripple replay during slow-wave and REM sleep. Cite at least 2 distinct neuroscience/PubMed/Nature URLs and compare biological sleep consolidation against continual LoRA/SVD fine-tuning.",
    },
    {
        "id": "craftsmanship_tacit_knowledge",
        "domain": "philosophy",
        "title": "Michael Polanyi's Tacit Knowledge, Craft Traditions, and the Limits of Formal Specification",
        "prompt": "Explore Michael Polanyi's 'Personal Knowledge' (1958) — 'we can know more than we can tell' — and James C. Scott's concept of 'metis' vs. 'techne' in Seeing Like a State. Cite at least 2 distinct academic/philosophical URLs and reflect on what distinguishes practical wisdom from rigid rule-following.",
    },
]


def _salon_topics_path() -> Path:
    return _swarm_dir() / "curiosity_topics.json"


def _load_salon_topics() -> list[dict[str, str]]:
    p = _salon_topics_path()
    if not p.is_file():
        try:
            swarm_protocol._atomic_write_json(p, {"topics": DEFAULT_SALON_TOPICS})
        except Exception:
            return list(DEFAULT_SALON_TOPICS)
        return list(DEFAULT_SALON_TOPICS)
    doc = swarm_protocol._read_json(p, {})
    raw = doc.get("topics") if isinstance(doc, dict) else doc
    if isinstance(raw, list) and raw:
        valid = [t for t in raw if isinstance(t, dict) and t.get("title") and t.get("prompt")]
        if valid:
            return valid
    return list(DEFAULT_SALON_TOPICS)


def _circadian_night_key(local_dt: dt.datetime, w_start: int) -> str:
    """Derive a single night key across midnight relative to waking-start hour (SP-AA66C8 / #646)."""
    shifted = local_dt - dt.timedelta(hours=max(0, min(23, int(w_start))))
    return shifted.strftime("%Y-%m-%d")


# ── Storage Paths ────────────────────────────────────────────────────────────

def _swarm_dir() -> Path:
    d = swarm_protocol._swarm_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return _swarm_dir() / "curiosity_config.json"


def _queue_path() -> Path:
    return _swarm_dir() / "curiosity_queue.json"


def _state_path() -> Path:
    return _swarm_dir() / "curiosity_state.json"


def _recall_db_path() -> Path:
    env_db = os.environ.get("RECALL_DB", "").strip()
    if env_db:
        return Path(env_db)
    return swarm_protocol._george_dir() / "recall.db"


def _lora_traces_path() -> Path:
    tdir = swarm_protocol._george_dir() / "training"
    tdir.mkdir(parents=True, exist_ok=True)
    return tdir / "curiosity_traces.jsonl"


def _journal_md_path() -> Path:
    p = LODGE_DIR / "journal.md"
    if p.is_file():
        return p
    alt = swarm_protocol._george_dir() / "journal.md"
    return alt


def _atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    """Write text atomically with restrictive mode set BEFORE writing bytes (zero 0644 TOCTOU window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _update_state(patch: dict[str, Any]) -> dict[str, Any]:
    """Atomically read-modify-write curiosity_state.json under curiosity_state lock (prevents lost updates)."""
    def _op() -> dict[str, Any]:
        st = swarm_protocol._read_json(_state_path(), {})
        if not isinstance(st, dict):
            st = {}
        st.update(patch)
        swarm_protocol._atomic_write_json(_state_path(), st)
        return st

    return swarm_protocol._with_lock("curiosity_state", _op)


def _redact_text(text: str) -> str:
    s = str(text or "")
    for rx, repl in _REDACT_PATTERNS:
        s = rx.sub(repl, s)
    return s


def _sanitize_tag(tag: str) -> str:
    clean = TAG_SAFE_RE.sub("_", (tag or "").strip().lower()).strip("_")
    return clean[:48]


def _spark_fingerprint(source: str, key: str) -> str:
    raw = f"{source.strip().lower()}|{key.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ── Config & Profile Switcher ────────────────────────────────────────────────

def _validate_curiosity_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CURIOSITY_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    prof = str(raw.get("profile") or cfg["profile"]).strip().lower()
    if prof in SCHEDULE_PROFILES:
        cfg["profile"] = prof
    for bk in ("paused", "peer_first", "solo_fallback", "owner_dm_on_grounded", "owner_dm_on_operator_seed", "export_lora_traces"):
        if bk in raw:
            val = raw[bk]
            if isinstance(val, bool):
                cfg[bk] = val
            elif isinstance(val, str):
                cfg[bk] = val.strip().lower() in ("1", "true", "yes", "on")
            else:
                cfg[bk] = bool(val)
    bounds = {
        "min_spark_cooldown_sec": (300, 604800),
        "max_queue_size": (8, 256),
        "max_history_size": (10, 500),
        "max_trace_lines": (100, 10000),
        "waking_start_hour": (0, 23),
        "waking_end_hour": (0, 23),
        "interval_sec_override": (0, 86400),
        "gpu_idle_dwell_override": (0, 7200),
        "daily_turn_budget_override": (0, 200),
    }
    for k, (lo, hi) in bounds.items():
        if k in raw:
            try:
                cfg[k] = max(lo, min(hi, int(raw[k])))
            except (TypeError, ValueError):
                pass
    return cfg


def _effective_profile_spec(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return active schedule profile spec with any non-zero operator pacing overrides applied."""
    base = dict(SCHEDULE_PROFILES.get(cfg.get("profile", "rhythmic"), SCHEDULE_PROFILES["rhythmic"]))
    if base.get("interval_sec", 0) > 0:
        if int(cfg.get("interval_sec_override") or 0) > 0:
            base["interval_sec"] = max(300, int(cfg["interval_sec_override"]))
        if int(cfg.get("gpu_idle_dwell_override") or 0) > 0:
            base["gpu_idle_dwell_sec"] = max(30, int(cfg["gpu_idle_dwell_override"]))
        if int(cfg.get("daily_turn_budget_override") or 0) > 0:
            base["daily_turn_budget"] = max(1, int(cfg["daily_turn_budget_override"]))
    return base


def load_curiosity_config() -> dict[str, Any]:
    stored = swarm_protocol._read_json(_config_path(), {})
    cfg = _validate_curiosity_config(stored)
    env_prof = os.environ.get("SWARM_CURIOSITY_PROFILE", "").strip().lower()
    if env_prof in SCHEDULE_PROFILES:
        cfg["profile"] = env_prof
    cfg["active_profile_spec"] = _effective_profile_spec(cfg)
    return cfg


def update_curiosity_config(patch: dict[str, Any]) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        cur = swarm_protocol._read_json(_config_path(), {})
        merged = dict(DEFAULT_CURIOSITY_CONFIG)
        if isinstance(cur, dict):
            merged.update(cur)
        for k, v in (patch or {}).items():
            if k in DEFAULT_CURIOSITY_CONFIG:
                merged[k] = v
        clean = _validate_curiosity_config(merged)
        swarm_protocol._atomic_write_json(_config_path(), clean)
        return clean

    clean = swarm_protocol._with_lock("curiosity_config", _op)
    # Sync daily_turn_budget on dialogue_config when profile or budget override changes
    prof_spec = _effective_profile_spec(clean)
    if ("profile" in (patch or {}) or "daily_turn_budget_override" in (patch or {})) and prof_spec["daily_turn_budget"] > 0:
        try:
            swarm_dialogue.update_dialogue_config({"daily_turn_budget": prof_spec["daily_turn_budget"]})
        except Exception:
            pass
    out = dict(clean)
    out["active_profile_spec"] = dict(prof_spec)
    return out


def set_schedule_profile(profile: str) -> dict[str, Any]:
    prof = (profile or "").strip().lower()
    if prof not in SCHEDULE_PROFILES:
        return {"ok": False, "error": f"invalid_profile:{prof}", "valid_profiles": list(SCHEDULE_PROFILES.keys())}
    cfg = update_curiosity_config({"profile": prof, "paused": (prof == "off")})
    return {"ok": True, "profile": prof, "config": cfg}


# ── Queue Management ─────────────────────────────────────────────────────────

def _load_queue_doc() -> dict[str, Any]:
    doc = swarm_protocol._read_json(_queue_path(), {"pending": [], "history": [], "cooldowns": {}})
    if not isinstance(doc, dict):
        doc = {"pending": [], "history": [], "cooldowns": {}}
    doc.setdefault("pending", [])
    doc.setdefault("history", [])
    doc.setdefault("cooldowns", {})
    return doc


def seed_spark(
    topic: str,
    *,
    source: str = "operator",
    template: str = "",
    peer: str = "auto",
    context_refs: list[str] | None = None,
    source_scene_id: int | None = None,
    salience: float = 1.0,
    topic_tag: str = "curiosity",
    spark_key: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Enqueue a curiosity spark with fingerprint deduplication and bounded retention."""
    clean_topic = _redact_text((topic or "").strip())[:1600]
    if not clean_topic:
        return {"ok": False, "error": "empty_topic"}
    cfg = load_curiosity_config()
    now_ts = int(time.time())
    fp = _spark_fingerprint(source, spark_key or clean_topic[:180])
    operator_seeded = (source == "operator")
    tpl = template.strip().lower() if template else ("hypothesis_debate" if operator_seeded else "cross_check_intel")
    valid_tpls = set(swarm_dialogue.load_templates().get("templates", {}).keys())
    if tpl not in valid_tpls:
        tpl = "hypothesis_debate"
    refs = [_redact_text(str(x).strip())[:200] for x in (context_refs or []) if str(x).strip()][:10]
    clean_tag = _sanitize_tag(topic_tag) or "curiosity"
    sid = f"spk_{now_ts}_{secrets.token_hex(4)}"

    def _op() -> dict[str, Any]:
        doc = _load_queue_doc()
        pending = list(doc.get("pending") or [])
        cooldowns = dict(doc.get("cooldowns") or {})
        # Prune expired cooldowns
        cd_sec = int(cfg["min_spark_cooldown_sec"])
        cooldowns = {k: v for k, v in cooldowns.items() if now_ts - int(v or 0) < cd_sec * 2}

        if not force:
            if any(p.get("fingerprint") == fp for p in pending):
                return {"ok": True, "deduped": True, "reason": "already_queued", "fingerprint": fp}
            if not operator_seeded:
                last_seen = int(cooldowns.get(fp) or 0)
                if last_seen and (now_ts - last_seen) < cd_sec:
                    return {"ok": True, "deduped": True, "reason": "cooldown_active", "fingerprint": fp}

        spark = {
            "spark_id": sid,
            "fingerprint": fp,
            "source": source,
            "operator_seeded": operator_seeded,
            "topic": clean_topic,
            "template": tpl,
            "peer": (peer or "auto").strip() or "auto",
            "topic_tag": clean_tag,
            "context_refs": refs,
            "source_scene_id": int(source_scene_id) if source_scene_id else None,
            "salience": round(max(0.05, min(1.0, float(salience))), 3),
            "created_at": now_ts,
            "status": "pending",
        }
        pending.append(spark)
        # Priority sort: operator seeds first, then highest salience, then oldest-first for fairness
        pending.sort(key=lambda x: (0 if x.get("operator_seeded") else 1, -float(x.get("salience") or 0.5), int(x.get("created_at") or 0)))
        max_q = int(cfg["max_queue_size"])
        if len(pending) > max_q:
            # Never drop operator seeds when trimming
            ops = [x for x in pending if x.get("operator_seeded")]
            rest = [x for x in pending if not x.get("operator_seeded")][: max(0, max_q - len(ops))]
            pending = (ops + rest)[:max_q]
        doc["pending"] = pending
        doc["cooldowns"] = cooldowns
        swarm_protocol._atomic_write_json(_queue_path(), doc)
        return {"ok": True, "deduped": False, "spark": spark, "queue_depth": len(pending)}

    return swarm_protocol._with_lock("curiosity_queue", _op)


def _pop_next_spark(*, prefer_non_ops: bool = False) -> dict[str, Any] | None:
    now_ts = int(time.time())

    def _op() -> dict[str, Any] | None:
        doc = _load_queue_doc()
        pending = list(doc.get("pending") or [])
        if not pending:
            return None
        pending.sort(key=lambda x: (0 if x.get("operator_seeded") else 1, -float(x.get("salience") or 0.5), int(x.get("created_at") or 0)))
        pick_idx = 0
        # Anti-navel-gazing fairness: never run internal ops_delta back-to-back if an
        # external intellectual_salon / domain_signal / jamesian_fringe spark is waiting
        # (operator seeds always keep top priority at index 0).
        if prefer_non_ops and not pending[0].get("operator_seeded") and pending[0].get("source") == "ops_delta":
            for i, cand in enumerate(pending):
                if cand.get("source") != "ops_delta":
                    pick_idx = i
                    break
        spark = pending.pop(pick_idx)
        spark["dispatched_at"] = now_ts
        doc["pending"] = pending
        swarm_protocol._atomic_write_json(_queue_path(), doc)
        return spark

    return swarm_protocol._with_lock("curiosity_queue", _op)


def _stamp_spark_cooldown(fingerprint: str, now_ts: int | None = None) -> None:
    """Stamp spark cooldown ONLY after dispatch/completion succeeds (crash-safe)."""
    if not fingerprint:
        return
    ts = int(time.time()) if now_ts is None else int(now_ts)

    def _op() -> None:
        doc = _load_queue_doc()
        doc.setdefault("cooldowns", {})[fingerprint] = ts
        swarm_protocol._atomic_write_json(_queue_path(), doc)

    swarm_protocol._with_lock("curiosity_queue", _op)


def _requeue_spark(spark: dict[str, Any], *, reason: str = "yielded") -> None:
    """Put a yielded/preempted spark back onto the front of the pending queue without losing it."""
    if not spark:
        return
    cfg = load_curiosity_config()

    def _op() -> None:
        doc = _load_queue_doc()
        pending = list(doc.get("pending") or [])
        s2 = dict(spark)
        s2["status"] = "pending"
        s2["requeued_reason"] = reason
        s2["requeued_at"] = int(time.time())
        pending.insert(0, s2)
        doc["pending"] = pending[: int(cfg["max_queue_size"])]
        swarm_protocol._atomic_write_json(_queue_path(), doc)

    swarm_protocol._with_lock("curiosity_queue", _op)


def _record_spark_history(spark: dict[str, Any], outcome: dict[str, Any]) -> None:
    cfg = load_curiosity_config()
    now_ts = int(time.time())

    def _op() -> None:
        doc = _load_queue_doc()
        hist = list(doc.get("history") or [])
        entry = {
            "spark_id": spark.get("spark_id"),
            "source": spark.get("source"),
            "operator_seeded": bool(spark.get("operator_seeded")),
            "topic_preview": str(spark.get("topic") or "")[:180],
            "template": spark.get("template"),
            "topic_tag": spark.get("topic_tag"),
            "source_scene_id": spark.get("source_scene_id"),
            "mode": outcome.get("mode", ""),
            "peer": outcome.get("peer", ""),
            "thread_id": outcome.get("thread_id", ""),
            "status": outcome.get("status", ""),
            "grounded": outcome.get("grounded"),
            "scene_id": outcome.get("scene_id"),
            "owner_dm_sent": bool(outcome.get("owner_dm_sent", False)),
            "completed_at": now_ts,
        }
        hist.insert(0, entry)
        doc["history"] = hist[: int(cfg["max_history_size"])]
        swarm_protocol._atomic_write_json(_queue_path(), doc)

    swarm_protocol._with_lock("curiosity_queue", _op)


# ── 4 Grounded Spark Miners ──────────────────────────────────────────────────

def _mine_jamesian_fringe(limit: int = 3) -> list[dict[str, Any]]:
    """Miner 1: Surface fading/sediment or low-link high-salience scenes & cross-day tag tensions from recall.db."""
    db_path = _recall_db_path()
    if not db_path.is_file():
        return []
    sparks: list[dict[str, Any]] = []
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        con.execute("PRAGMA busy_timeout=3000")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "scenes" not in tables or "scene_tags" not in tables:
            return []

        # 1a. Fading/sediment or under-linked high-salience scenes (William James fringe reinstatement)
        rows = con.execute(
            """
            SELECT s.scene_id, s.tier, s.salience, s.link_count, s.ts, s.content,
                   COALESCE(c.source, ''), COALESCE(c.section, ''),
                   GROUP_CONCAT(DISTINCT st.tag) AS tags
            FROM scenes s
            LEFT JOIN chunks c ON c.id = s.chunk_id
            LEFT JOIN scene_tags st ON st.scene_id = s.scene_id
            WHERE LENGTH(s.content) >= 140
              AND COALESCE(s.provenance_tool, '') != 'ref'
              AND COALESCE(c.source, '') NOT LIKE 'swarm:%'
              AND s.content NOT LIKE 'Completed task: Private peer dialogue%'
              AND s.content NOT LIKE 'Completed task: Private peer exploration%'
              AND s.content NOT LIKE 'Shift check-in from%'
              AND s.content NOT LIKE '%Any active delegations%'
              AND s.content NOT LIKE 'PRIMARY OBJECTIVE%'
              AND s.content NOT LIKE '[Curiosity Spark%'
              AND s.content NOT LIKE 'Bash code: wrap in%'
            GROUP BY s.scene_id
            ORDER BY
              CASE s.tier WHEN 'fading' THEN 0 WHEN 'sediment' THEN 1 ELSE 2 END,
              s.link_count ASC,
              s.salience DESC,
              s.ts ASC
            LIMIT 25
            """
        ).fetchall()

        picked = 0
        for row in rows:
            if picked >= max(1, limit - 1):
                break
            scene_id, tier, salience, link_cnt, ts_str, content, src, sect, tags_csv = row
            raw_tags = [t.strip().lower() for t in str(tags_csv or "").split(",") if t.strip()]
            meaningful_tags = [t for t in raw_tags if t not in _NOISY_TAGS and len(t) >= 3]
            if not meaningful_tags:
                continue
            snippet = re.sub(r"\s+", " ", _redact_text(content)).strip()[:340]
            if len(snippet) < 80:
                continue
            top_tags = meaningful_tags[:4]
            topic_tag = _sanitize_tag(top_tags[0]) or "fringe"
            title_hint = (sect or src or f"scene #{scene_id}").strip()[:100]
            topic = (
                f"Jamesian Fringe Reinstatement (scene:{scene_id}, tier={tier}, links={link_cnt}, tags={', '.join(top_tags)}): "
                f"Re-examine this older/under-linked memory from '{title_hint}': \"{snippet}\". "
                f"Stress-test whether its conclusions still hold against our current codebase/world state, "
                f"identify any contradictions or outdated assumptions, and synthesize a grounded update with verifiable anchors."
            )
            sparks.append({
                "source": "jamesian_fringe",
                "spark_key": f"scene:{scene_id}",
                "topic": topic,
                "template": "cross_check_intel" if any(t in ("osint", "arxiv", "search", "research") for t in top_tags) else "hypothesis_debate",
                "topic_tag": topic_tag,
                "context_refs": [f"scene:{scene_id}"],
                "source_scene_id": int(scene_id),
                "salience": min(0.92, max(0.55, float(salience or 0.5) + (0.15 if tier in ("fading", "sediment") else 0.05))),
            })
            picked += 1

        # 1b. Cross-day associative tension: two NON-SWARM scenes sharing a meaningful domain tag >= 24h apart
        if len(sparks) < limit:
            noisy_sql = ",".join(f"'{t}'" for t in sorted(_NOISY_TAGS))
            pair = con.execute(
                f"""
                SELECT st1.tag, s1.scene_id, s1.content, s1.ts, s2.scene_id, s2.content, s2.ts
                FROM scene_tags st1
                JOIN scene_tags st2 ON st1.tag = st2.tag AND st1.scene_id < st2.scene_id
                JOIN scenes s1 ON s1.scene_id = st1.scene_id
                JOIN scenes s2 ON s2.scene_id = st2.scene_id
                LEFT JOIN chunks c1 ON c1.id = s1.chunk_id
                LEFT JOIN chunks c2 ON c2.id = s2.chunk_id
                WHERE st1.tag NOT IN ({noisy_sql})
                  AND LENGTH(st1.tag) >= 4
                  AND LENGTH(s1.content) >= 120 AND LENGTH(s2.content) >= 120
                  AND COALESCE(s1.provenance_tool, '') != 'ref'
                  AND COALESCE(s2.provenance_tool, '') != 'ref'
                  AND COALESCE(c1.source, '') NOT LIKE 'swarm:%'
                  AND COALESCE(c2.source, '') NOT LIKE 'swarm:%'
                  AND s1.content NOT LIKE '# Swarm Peer Dialogue Digest%'
                  AND s2.content NOT LIKE '# Swarm Peer Dialogue Digest%'
                  AND s1.content NOT LIKE 'Swarm Peer Dialogue Digest%'
                  AND s2.content NOT LIKE 'Swarm Peer Dialogue Digest%'
                  AND s1.content NOT LIKE '[Curiosity Spark%'
                  AND s2.content NOT LIKE '[Curiosity Spark%'
                  AND s1.content NOT LIKE 'Completed task: Private peer%'
                  AND s2.content NOT LIKE 'Completed task: Private peer%'
                  AND s1.content NOT LIKE 'Shift check-in from%'
                  AND s2.content NOT LIKE 'Shift check-in from%'
                  AND s1.content NOT LIKE 'PRIMARY OBJECTIVE%'
                  AND s2.content NOT LIKE 'PRIMARY OBJECTIVE%'
                  AND s1.content NOT LIKE 'Bash code: wrap in%'
                  AND s2.content NOT LIKE 'Bash code: wrap in%'
                  AND substr(s1.ts, 1, 10) != substr(s2.ts, 1, 10)
                ORDER BY (s1.salience + s2.salience) DESC, s2.ts DESC
                LIMIT 1
                """
            ).fetchone()
            if pair:
                tag, sid1, c1, ts1, sid2, c2, ts2 = pair
                sn1 = re.sub(r"\s+", " ", _redact_text(c1)).strip()[:180]
                sn2 = re.sub(r"\s+", " ", _redact_text(c2)).strip()[:180]
                sparks.append({
                    "source": "jamesian_fringe",
                    "spark_key": f"pair:{sid1}:{sid2}:{tag}",
                    "topic": (
                        f"Jamesian Associative Synthesis on tag '{tag}' (scene:{sid1} [{str(ts1)[:10]}] ↔ scene:{sid2} [{str(ts2)[:10]}]): "
                        f"Earlier scene: \"{sn1}\" | Later scene: \"{sn2}\". "
                        f"Compare both memories for drift, contradiction, or emergent pattern, and verify what changed."
                    ),
                    "template": "hypothesis_debate",
                    "topic_tag": _sanitize_tag(tag) or "synthesis",
                    "context_refs": [f"scene:{sid1}", f"scene:{sid2}"],
                    "source_scene_id": int(sid1),
                    "salience": 0.84,
                })
    except Exception:
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return sparks


def _extract_journal_open_question(tail: str) -> str:
    """Return the most recent genuine prose open question from a journal tail, ignoring git '??' / status lines."""
    for ln in reversed((tail or "").splitlines()):
        s = ln.strip(" -*>\t")
        s_low = s.lower()
        if (
            s.endswith("?")
            and "??" not in s
            and not s.startswith("#")
            and not s.startswith("`")
            and not re.match(r"^[MADRCU?]{1,2}\s+\S+", s)
            and "any active delegations" not in s_low
            and "what is your current git sha" not in s_low
            and "shift check-in from" not in s_low
            and 25 <= len(s) <= 260
            and len(re.findall(r"[A-Za-z]{2,}", s)) >= 5
        ):
            return s
    return ""


def _mine_operational_deltas(limit: int = 2) -> list[dict[str, Any]]:
    """Miner 2: Recent failed/stalled task_terminal_outcomes, fresh git commits, and open journal questions."""
    sparks: list[dict[str, Any]] = []
    db_path = _recall_db_path()
    # 2a. Recent terminal failures/stalls from recall.db
    if db_path.is_file():
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            con.execute("PRAGMA busy_timeout=3000")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "task_terminal_outcomes" in tables:
                rows = con.execute(
                    """
                    SELECT task_boundary, outcome_class, reason_code, recorded_at
                    FROM task_terminal_outcomes
                    WHERE outcome_class IN (
                        'blocked_by_capability','blocked_by_policy','user_terminated',
                        'STALL','LOOP','TOOL_FAIL','MAX_TURNS','TIMEOUT','ABORTED'
                    )
                    ORDER BY recorded_at DESC
                    LIMIT 3
                    """
                ).fetchall()
                if rows:
                    tb, oc, rc, rec_at = rows[0]
                    sparks.append({
                        "source": "ops_delta",
                        "spark_key": f"outcome:{tb}:{oc}",
                        "topic": (
                            f"Adversarial Post-Mortem Review (task={tb}, outcome={oc}, reason={rc or 'unspecified'}, at={rec_at}): "
                            f"Inspect what caused this recent non-success terminal outcome and debate concrete guardrails "
                            f"or architecture simplifications with concrete file/commit anchors."
                        ),
                        "template": "peer_review",
                        "topic_tag": "postmortem",
                        "context_refs": [f"outcome:{tb}"],
                        "salience": 0.82,
                    })
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    # 2b. Latest git commit adversarial peer review
    if len(sparks) < limit:
        try:
            r = subprocess.run(
                ["git", "-c", f"safe.directory={LODGE_DIR}", "-C", str(LODGE_DIR), "log", "-n", "1", "--format=%h|%s"],
                capture_output=True, text=True, check=False, timeout=5,
            )
            if r.returncode == 0 and "|" in r.stdout:
                sha, subj = r.stdout.strip().split("|", 1)
                if sha and subj:
                    sparks.append({
                        "source": "ops_delta",
                        "spark_key": f"commit:{sha}",
                        "topic": (
                            f"Peer Architecture Review of recent commit:{sha} ('{subj[:140]}'): "
                            f"Try to break this change — look for race conditions, Termux/container parity gaps, "
                            f"missing edge-case tests, or simpler designs."
                        ),
                        "template": "peer_review",
                        "topic_tag": "code_review",
                        "context_refs": [f"commit:{sha}"],
                        "salience": 0.78,
                    })
        except Exception:
            pass

    # 2c. Unresolved open questions in $LODGE_DIR/journal.md (strict prose question filter; ignore git '??')
    if len(sparks) < limit:
        jf = _journal_md_path()
        if jf.is_file():
            try:
                tail = jf.read_text(encoding="utf-8", errors="replace")[-6000:]
                raw_q = _extract_journal_open_question(tail)
                if raw_q:
                    q = _redact_text(raw_q)
                    sparks.append({
                        "source": "ops_delta",
                        "spark_key": f"journal_q:{hashlib.sha256(q.encode()).hexdigest()[:12]}",
                        "topic": (
                            f"Open Question from Living Journal ({jf.name}): \"{q}\" — "
                            f"Research and debate this question together with tool-verified evidence and record a grounded answer."
                        ),
                        "template": "hypothesis_debate",
                        "topic_tag": "journal_reflection",
                        "context_refs": [f"file:{jf.name}"],
                        "salience": 0.74,
                    })
            except Exception:
                pass
    return sparks[:limit]


_CREATIVE_FICTION_NAME_RE = re.compile(
    r"^(?:chapter|story|fiction|novel|poem|tale|creative)[-_.]",
    re.IGNORECASE,
)
_CREATIVE_FICTION_HEAD_RE = re.compile(
    r"(?:collaborative\s+fiction|^#{1,3}\s*chapter\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b)",
    re.IGNORECASE | re.MULTILINE,
)


def _is_creative_fiction_memory(path: Path, head_text: str) -> bool:
    """Return True if a memory file is creative fiction rather than a fact-checkable research dossier."""
    if _CREATIVE_FICTION_NAME_RE.match(path.name):
        return True
    if _CREATIVE_FICTION_HEAD_RE.search(head_text):
        return True
    return False


def _mine_domain_signals(limit: int = 2) -> list[dict[str, Any]]:
    """Miner 3: Live domain signals (Cardano trading desk metrics when present + recent research dossiers)."""
    sparks: list[dict[str, Any]] = []
    gdir = swarm_protocol._george_dir()

    # 3a. Trading desk markout / open trip signals (optional; gracefully skipped on nodes without trading.db)
    tdb = gdir / "finance" / "trading.db"
    if tdb.is_file():
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{tdb}?mode=ro", uri=True, timeout=2.0)
            con.execute("PRAGMA busy_timeout=2000")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "sim_trades" in tables:
                row = con.execute(
                    "SELECT sim_id, strategy, asset, entry_price, size_ada, status, net_pnl_ada "
                    "FROM sim_trades ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if row:
                    sim_id, strat, asset, epx, sz, st, pnl = row
                    sparks.append({
                        "source": "domain_signal",
                        "spark_key": f"trade:{sim_id}",
                        "topic": (
                            f"Quantitative Strategy Stress-Test ({strat} on {asset}, signal={sim_id}, "
                            f"entry={epx}, size={sz} ADA, status={st}, net_pnl={pnl}): "
                            f"Include all relevant parameters inline and debate regime risk, adverse selection markouts, "
                            f"and fee-friction edge with concrete mathematical checks."
                        ),
                        "template": "hypothesis_debate",
                        "topic_tag": "trading",
                        "context_refs": [f"file:.george/finance/trading_policy.json"],
                        "salience": 0.76,
                    })
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    # 3b. Recently touched memory/research dossier (non-swarm)
    if len(sparks) < limit:
        mem_dir = gdir / "memories"
        if mem_dir.is_dir():
            try:
                cutoff = time.time() - 7 * 86400
                cands = [
                    p for p in mem_dir.glob("*.md")
                    if not p.name.startswith("swarm_") and p.name != "INDEX.md" and p.stat().st_mtime >= cutoff
                ]
                cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                for p in cands:
                    raw_head = p.read_text(encoding="utf-8", errors="replace")[:500]
                    if _is_creative_fiction_memory(p, raw_head):
                        continue
                    excerpt = re.sub(r"\s+", " ", _redact_text(raw_head)).strip()[:320]
                    sparks.append({
                        "source": "domain_signal",
                        "spark_key": f"dossier:{p.name}:{int(p.stat().st_mtime)//3600}",
                        "topic": (
                            f"Cross-Check Recent Memory Dossier (`file:.george/memories/{p.name}`): "
                            f"\"{excerpt}\". Independently cross-verify its key claims or extend it with fresh findings."
                        ),
                        "template": "cross_check_intel",
                        "topic_tag": "research",
                        "context_refs": [f"file:.george/memories/{p.name}"],
                        "salience": 0.72,
                    })
                    break
            except Exception:
                pass
    return sparks[:limit]


def _mine_intellectual_salon(limit: int = 3) -> list[dict[str, Any]]:
    """Miner 4: External Philosophy, Science, History & Systems Inquiry for rich Sleep-Cycle learning."""
    topics = _load_salon_topics()
    if not topics:
        return []
    qdoc = _load_queue_doc()
    cooldowns = qdoc.get("cooldowns") or {}
    pending = list(qdoc.get("pending") or [])
    pending_fps = {p.get("fingerprint") for p in pending}
    pending_salon = sum(1 for p in pending if p.get("source") == "intellectual_salon")
    # Keep mine_curiosity_sparks() idempotent: once `limit` salon sparks are already queued,
    # re-emit the same top-`limit` candidates so seed_spark deduplicates cleanly without flooding the queue.
    cfg = load_curiosity_config()
    now_ts = int(time.time())
    cd_sec = int(cfg["min_spark_cooldown_sec"])

    # Rotate deterministically by day so peers explore diverse topics rather than repeating #0
    day_seed = int(dt.datetime.now(dt.timezone.utc).strftime("%Y%j"))
    offset = day_seed % len(topics)
    ordered = topics[offset:] + topics[:offset]

    sparks: list[dict[str, Any]] = []
    for item in ordered:
        if len(sparks) >= limit:
            break
        tid = str(item.get("id") or hashlib.sha256(str(item.get("title") or "").encode()).hexdigest()[:10])
        domain = _sanitize_tag(str(item.get("domain") or "philosophy")) or "philosophy"
        title = str(item.get("title") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not title or not prompt:
            continue
        skey = f"salon:{tid}"
        fp = _spark_fingerprint("intellectual_salon", skey)
        if fp in pending_fps and pending_salon < limit:
            continue
        last_seen = int(cooldowns.get(fp) or 0)
        if last_seen and (now_ts - last_seen) < cd_sec:
            continue
        sparks.append({
            "source": "intellectual_salon",
            "spark_key": skey,
            "topic": (
                f"Intellectual Salon ({domain.title()} · {title}): {prompt} "
                f"Focus strictly on the external domain, primary literature, and empirical/philosophical reasoning "
                f"(NOT internal git commits or repo drift) so our synthesis enriches long-term world knowledge."
            ),
            "template": "hypothesis_debate",
            "topic_tag": domain,
            "context_refs": [],
            "salience": 0.86,
        })
    return sparks


def mine_curiosity_sparks() -> dict[str, Any]:
    """Run all grounded spark miners (external salon prioritized >= 60%) and enqueue novel candidates."""
    mined = (
        _mine_intellectual_salon(limit=3)
        + _mine_jamesian_fringe(limit=2)
        + _mine_domain_signals(limit=1)
        + _mine_operational_deltas(limit=1)
    )
    added = 0
    deduped = 0
    for s in mined:
        res = seed_spark(
            s["topic"],
            source=s["source"],
            template=s.get("template", "hypothesis_debate"),
            topic_tag=s.get("topic_tag", "curiosity"),
            context_refs=s.get("context_refs"),
            source_scene_id=s.get("source_scene_id"),
            salience=float(s.get("salience", 0.7)),
            spark_key=s.get("spark_key", ""),
        )
        if res.get("ok") and not res.get("deduped"):
            added += 1
        elif res.get("deduped"):
            deduped += 1
    doc = _load_queue_doc()
    return {"ok": True, "mined": len(mined), "added": added, "deduped": deduped, "queue_depth": len(doc.get("pending") or [])}


# ── William James Layer-1 Seeding & Reinstatement + LoRA Dream Feed ──────────

def seed_william_james_memory(
    *,
    thread_id: str,
    title: str,
    digest_md: str,
    memory_path: str,
    peer: str,
    topic_tag: str,
    intent: str,
    anchors: list[str],
    source_scene_id: int | None = None,
    provenance_channel: str = "swarm_mqtt",
) -> dict[str, Any]:
    """Atomically index a grounded curiosity memory into recall.db (chunks + 1:1 vivid scenes + scene_tags)
    and reinstate any originating cold/fading William James fringe scene.
    """
    db_path = _recall_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_content = _redact_text(digest_md).strip()[:16000]
    clean_title = _redact_text(title or f"Swarm Curiosity — {thread_id}").strip()[:200]
    source_key = f"swarm:{thread_id}"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(str(db_path), timeout=5.0)
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA journal_mode=WAL")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "chunks" not in tables or "scenes" not in tables or "scene_tags" not in tables:
            schema_f = LODGE_DIR / "data" / "schemas" / "recall.sql"
            if schema_f.is_file():
                con.executescript(schema_f.read_text(encoding="utf-8", errors="replace"))

        with con:
            existing = con.execute("SELECT id FROM chunks WHERE source = ? LIMIT 1", (source_key,)).fetchone()
            if existing:
                chunk_id = int(existing[0])
                con.execute(
                    "UPDATE chunks SET section=?, content=?, filepath=?, indexed_at=? WHERE id=?",
                    (clean_title, clean_content, str(memory_path or ""), now_iso, chunk_id),
                )
            else:
                cur = con.execute(
                    "INSERT INTO chunks (source, section, content, filepath, indexed_at) VALUES (?, ?, ?, ?, ?)",
                    (source_key, clean_title, clean_content, str(memory_path or ""), now_iso),
                )
                chunk_id = int(cur.lastrowid)

            ex_sc = con.execute("SELECT scene_id FROM scenes WHERE chunk_id = ? LIMIT 1", (chunk_id,)).fetchone()
            if ex_sc:
                scene_id = int(ex_sc[0])
                con.execute(
                    "UPDATE scenes SET ts=?, tier='vivid', salience=MAX(salience, 0.85), content=?, provenance_user=? WHERE scene_id=?",
                    (now_iso, clean_content, str(peer or "self"), scene_id),
                )
            else:
                cur_s = con.execute(
                    """
                    INSERT INTO scenes
                      (chunk_id, ts, provenance_channel, provenance_user, provenance_tool, provenance_session,
                       tier, salience, content, created_at)
                    VALUES (?, ?, ?, ?, 'swarm_curiosity', ?, 'vivid', 0.85, ?, ?)
                    """,
                    (chunk_id, now_iso, provenance_channel, str(peer or "self"), thread_id, clean_content, now_iso),
                )
                scene_id = int(cur_s.lastrowid)

            # Attach structured William James scene_tags (strict tag_class enum check!)
            tag_pairs: list[tuple[str, str]] = [
                ("swarm", "topic"),
                ("curiosity", "topic"),
                (_sanitize_tag(topic_tag) or "general", "topic"),
                (_sanitize_tag(intent) or "reflection", "decision_class"),
            ]
            peer_tag = _sanitize_tag(peer)
            if peer_tag:
                tag_pairs.append((peer_tag, "person"))
            for a in (anchors or [])[:6]:
                kind_part = str(a).split(":", 1)[0]
                t_clean = _sanitize_tag(kind_part)
                if t_clean:
                    tag_pairs.append((t_clean, "topic"))

            for tval, tcls in tag_pairs:
                if tval:
                    con.execute(
                        "INSERT OR IGNORE INTO scene_tags (scene_id, tag, tag_class) VALUES (?, ?, ?)",
                        (scene_id, tval, tcls),
                    )

            # William James Associative Reinstatement: pull originating cold/fading scene back to vivid!
            reinstated = False
            try:
                src_sid = int(source_scene_id) if source_scene_id is not None else 0
            except (TypeError, ValueError):
                src_sid = 0
            if src_sid > 0:
                cur_r = con.execute(
                    """
                    UPDATE scenes
                    SET tier = 'vivid',
                        salience = MIN(1.0, MAX(salience, 0.78)),
                        link_count = link_count + 1,
                        first_linked_ts = COALESCE(first_linked_ts, ?),
                        last_linked_ts = ?
                    WHERE scene_id = ?
                    """,
                    (now_iso, now_iso, src_sid),
                )
                reinstated = (cur_r.rowcount > 0)

        # Invalidate ephemeral Layer-2 flow.sh cache so next specious present weaves in the new vivid scene!
        flow_cache = swarm_protocol._george_dir() / "cache" / "flow"
        if flow_cache.is_dir():
            for cf in flow_cache.glob("*.json"):
                try:
                    cf.unlink()
                except OSError:
                    pass

        return {
            "ok": True,
            "db_path": str(db_path),
            "chunk_id": chunk_id,
            "scene_id": scene_id,
            "reinstated_scene_id": src_sid if (src_sid > 0 and reinstated) else None,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:240]}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def append_curiosity_lora_trace(
    *,
    thread_id: str,
    peer: str,
    topic_tag: str,
    turns: list[dict[str, Any]],
    anchors: list[str],
    scene_id: int | None = None,
    spark_id: str = "",
) -> dict[str, Any]:
    """Append a grounded, secret-redacted OpenAI-chat JSONL trace for overnight LoRA dream consolidation."""
    cfg = load_curiosity_config()
    if not cfg.get("export_lora_traces", True):
        return {"ok": True, "skipped": True, "reason": "lora_traces_disabled"}
    if not turns:
        return {"ok": False, "error": "empty_turns"}

    self_node = swarm_protocol._local_node_id()
    sys_msg = (
        f"You are {self_node}, a sovereign Blue Lodge craftsman node participating in a grounded "
        f"curiosity synthesis (topic={topic_tag}, peer={peer}). Every technical claim must be backed "
        f"by concrete file, commit, tool, or primary-source anchors."
    )
    cleaned_turns: list[tuple[str, str]] = []
    for t in turns:
        snd = str(t.get("sender") or "peer").strip() or "peer"
        body = _redact_text(str(t.get("message") or "")).strip()[:6000]
        if body:
            cleaned_turns.append((snd, body))
    if len(cleaned_turns) < 2:
        return {"ok": True, "skipped": True, "reason": "insufficient_dialogue_turns"}

    # Build a valid alternating [system, user, assistant, ...] SFT chat sequence ending on the final synthesis turn.
    # For 2-turn peer dialogues (e.g. George spark -> Hiram verified synthesis), Turn 1 is user and Turn 2 is assistant!
    # For odd turn counts >= 3 (e.g. t0, t1, t2), fold the opening context into the first user turn so final turn is assistant.
    messages: list[dict[str, str]] = [{"role": "system", "content": sys_msg}]
    if len(cleaned_turns) % 2 == 1:
        s0, b0 = cleaned_turns[0]
        s1, b1 = cleaned_turns[1]
        messages.append({"role": "user", "content": f"[{s0}]: {b0}\n\n[{s1}]: {b1}"})
        tail = cleaned_turns[2:]
        next_role = "assistant"
    else:
        tail = cleaned_turns
        next_role = "user"
    for snd, body in tail:
        prefix = f"[{snd}]: " if next_role == "user" else ""
        messages.append({"role": next_role, "content": f"{prefix}{body}"})
        next_role = "assistant" if next_role == "user" else "user"

    # Guarantee valid SFT sequence ending with an assistant turn
    if len(messages) < 3 or messages[-1]["role"] != "assistant":
        return {"ok": True, "skipped": True, "reason": "no_assistant_synthesis_turn"}

    record = {
        "messages": messages,
        "tools": [],
        "meta": {
            "source": "swarm_curiosity",
            "outcome": "SUCCESS",
            "grounded": True,
            "thread_id": thread_id,
            "spark_id": spark_id,
            "peer": peer,
            "topic_tag": topic_tag,
            "anchors": list(anchors[:10]),
            "scene_id": scene_id,
            "ts": int(time.time()),
        },
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    max_lines = int(cfg.get("max_trace_lines") or 2000)
    tpath = _lora_traces_path()

    def _op() -> int:
        existing: list[str] = []
        if tpath.is_file():
            try:
                for ln in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        obj = json.loads(ln)
                        if (obj.get("meta") or {}).get("thread_id") == thread_id:
                            continue
                    except ValueError:
                        continue
                    existing.append(ln)
            except OSError:
                existing = []
        existing.append(line)
        if len(existing) > max_lines:
            existing = existing[-max_lines:]
        _atomic_write_text(tpath, "\n".join(existing) + "\n", mode=0o600)
        return len(existing)

    total = swarm_protocol._with_lock("curiosity_lora_traces", _op)
    return {"ok": True, "trace_path": str(tpath), "total_traces": total}


def _read_traces_snapshot(limit: int = 20) -> tuple[int, list[dict[str, Any]]]:
    """Read curiosity_traces.jsonl ONCE to derive consistent (total_count, recent_traces) without double-read races."""
    tpath = _lora_traces_path()
    if not tpath.is_file():
        return 0, []
    out: list[dict[str, Any]] = []
    try:
        lines = [ln for ln in tpath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        total = len(lines)
        for ln in reversed(lines[-max(1, limit):]):
            try:
                obj = json.loads(ln)
            except ValueError:
                continue
            meta = obj.get("meta") or {}
            last_asst = ""
            for m in reversed(obj.get("messages") or []):
                if m.get("role") == "assistant":
                    last_asst = str(m.get("content") or "")[:240]
                    break
            out.append({
                "thread_id": meta.get("thread_id", ""),
                "spark_id": meta.get("spark_id", ""),
                "peer": meta.get("peer", ""),
                "topic_tag": meta.get("topic_tag", ""),
                "anchors": meta.get("anchors") or [],
                "scene_id": meta.get("scene_id"),
                "ts": meta.get("ts"),
                "preview": last_asst,
            })
        return total, out
    except Exception:
        return 0, []


def list_recent_traces(limit: int = 20) -> list[dict[str, Any]]:
    _total, traces = _read_traces_snapshot(limit=limit)
    return traces


# ── Strictly Private Owner Discord DM ────────────────────────────────────────

def send_owner_curiosity_dm(summary_text: str) -> tuple[bool, str]:
    """Send a high-signal curiosity discovery STRICTLY via private Discord DM to DISCORD_OWNER_ID(S).
    NEVER falls back to public Discord channels!
    """
    soc_sh = LODGE_DIR / "lib" / "comms" / "social.sh"
    if not soc_sh.is_file():
        return False, "social_sh_missing"
    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(swarm_protocol._george_dir())
    env["SWARM_OWNER_DM_MSG"] = _redact_text(summary_text)[:1800]
    cmd_str = (
        'source "$LODGE_DIR/lib/comms/social.sh" >/dev/null 2>&1 || exit 1; '
        '_owners="${DISCORD_OWNER_IDS:-${DISCORD_OWNER_ID:-}}"; '
        'if [ -z "$_owners" ] && declare -f api_get_key >/dev/null 2>&1; then '
        '  _owners=$(api_get_key "DISCORD_OWNER_IDS" 2>/dev/null || api_get_key "DISCORD_OWNER_ID" 2>/dev/null || true); '
        'fi; '
        '_first_owner=$(printf "%s" "$_owners" | tr "," "\n" | tr -d " \\t\\r" | grep -E "^[0-9]{15,22}$" | head -n 1); '
        'if [ -z "$_first_owner" ]; then echo "no_discord_owner_id_configured" >&2; exit 2; fi; '
        'discord_dm "$_first_owner" "$SWARM_OWNER_DM_MSG"'
    )
    try:
        r = subprocess.run(["bash", "-c", cmd_str], env=env, capture_output=True, text=True, check=False, timeout=25)
        return (r.returncode == 0), (r.stderr or r.stdout or "").strip()[:200]
    except Exception as exc:
        return False, str(exc)[:200]


# ── GPU Idle Dwell & Collision Checks ────────────────────────────────────────

def check_gpu_idle_dwell(required_dwell_sec: int) -> tuple[bool, str, int]:
    """Return (is_idle_long_enough, reason, observed_idle_sec) using lease_manager."""
    now_ts = int(time.time())
    try:
        sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
        import lease_manager  # noqa: E402
        st_all = lease_manager.get_all_statuses()
        eps = st_all.get("endpoints") or []
        if not eps:
            return True, "no_local_gpu_endpoints", required_dwell_sec
        latest_busy_ts = 0
        for ep in eps:
            status = str(ep.get("status") or "IDLE").upper()
            active = ep.get("active_leases") or []
            waiters = ep.get("waiters") or []
            if status != "IDLE" or active or waiters:
                return False, f"gpu_busy:{ep.get('endpoint_id')}:{status}", 0
            # Track last lease activity timestamp (only from endpoints that have granted leases)
            granted = int((ep.get("stats") or {}).get("granted") or 0)
            if granted > 0:
                latest_busy_ts = max(latest_busy_ts, int(ep.get("updated_at") or 0))
        if latest_busy_ts <= 0:
            return True, "gpu_idle_clean", required_dwell_sec
        idle_sec = max(0, now_ts - latest_busy_ts)
        if idle_sec < int(required_dwell_sec):
            return False, f"gpu_dwell_waiting:{idle_sec}s/{required_dwell_sec}s", idle_sec
        return True, "gpu_idle_dwell_met", idle_sec
    except Exception as exc:
        return True, f"lease_manager_unavailable:{str(exc)[:60]}", required_dwell_sec


def record_yield_backoff(now_ts: int | None = None) -> None:
    """Stamp last_yielded_at so the curiosity scheduler backs off politely after P100 preemption."""
    ts = int(time.time()) if now_ts is None else int(now_ts)
    _update_state({"last_yielded_at": ts})


def _has_open_curiosity_thread(peer: str, window_sec: int = 1800) -> bool:
    """Prevent dual-initiation collisions when an open curiosity thread already exists with `peer`."""
    now_ts = int(time.time())
    idx = swarm_protocol._read_json(swarm_dialogue._threads_index_path(), {"threads": {}})
    for t in (idx.get("threads") or {}).values():
        if t.get("status") != "open":
            continue
        t_peer = str(t.get("peer") or "").lower()
        updated = int(t.get("updated_at") or 0)
        if peer and t_peer == peer.lower() and (now_ts - updated) < window_sec:
            return True
    return False


# ── Solo Contemplation Fallback Consolidation ────────────────────────────────

def _consolidate_solo_curiosity(
    *,
    spark: dict[str, Any],
    solo_output: str,
    journal_writer: Callable[[str], tuple[bool, str]] | None = None,
    owner_dm_sender: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Run the exact same William James memory seeding, LoRA trace export & Owner DM pipeline for solo runs."""
    self_node = swarm_protocol._local_node_id()
    now_ts = int(time.time())
    tid = f"solo_{now_ts}_{secrets.token_hex(4)}"
    turns = [
        {"sender": "curiosity_spark", "turn_index": 1, "intent": "question", "message": spark.get("topic", ""), "context_refs": spark.get("context_refs") or []},
        {"sender": self_node, "turn_index": 2, "intent": "reflection", "message": solo_output, "context_refs": spark.get("context_refs") or []},
    ]
    grounded, anchors, ground_reason = swarm_dialogue.evaluate_thread_grounding(turns)
    meta = {
        "ring_id": "local",
        "peer": self_node,
        "topic_tag": spark.get("topic_tag") or "curiosity",
    }
    digest_md = swarm_dialogue._build_thread_digest_markdown(tid, meta, turns, anchors)

    j_fn = journal_writer or swarm_dialogue._write_journal_entry
    j_ok, j_err = j_fn(digest_md)

    mem_path = ""
    mem_promoted = False
    wj_res: dict[str, Any] = {}
    trace_res: dict[str, Any] = {}
    # Weak-URL-only grounding (SP-E2D407): solo journal digest still written, but
    # no memory promotion / William James seeding / LoRA export for URL-anchored-only runs.
    weak_url_only = (ground_reason == swarm_dialogue.GROUNDED_WEAK_URL_ONLY)
    if grounded and not weak_url_only:
        gdir = swarm_protocol._george_dir()
        date_tag = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
        mem_dir = gdir / "memories"
        mem_dir.mkdir(parents=True, exist_ok=True)
        mp = mem_dir / f"swarm_{date_tag}_{tid}.md"
        _atomic_write_text(mp, digest_md, mode=0o600)
        mem_path = str(mp)
        mem_promoted = True
        wj_res = seed_william_james_memory(
            thread_id=tid,
            title=f"Solo Curiosity Synthesis — {meta['topic_tag']}",
            digest_md=digest_md,
            memory_path=mem_path,
            peer=self_node,
            topic_tag=meta["topic_tag"],
            intent="reflection",
            anchors=anchors,
            source_scene_id=spark.get("source_scene_id"),
            provenance_channel="curiosity_solo",
        )
        trace_res = append_curiosity_lora_trace(
            thread_id=tid,
            peer=self_node,
            topic_tag=meta["topic_tag"],
            turns=turns,
            anchors=anchors,
            scene_id=wj_res.get("scene_id"),
            spark_id=str(spark.get("spark_id") or ""),
        )

    harvested_proposals: list[dict[str, Any]] = []
    if grounded:
        try:
            import swarm_proposals  # noqa: E402
            p_res = swarm_proposals.harvest_thread_proposals(
                thread_id=tid,
                turns=turns,
                thread_meta=meta,
                anchors=anchors,
                discord_poster=owner_dm_sender,
            )
            if isinstance(p_res, dict) and p_res.get("proposals"):
                harvested_proposals = list(p_res.get("proposals") or [])
        except Exception:
            pass

    cfg = load_curiosity_config()
    should_dm = (grounded and cfg.get("owner_dm_on_grounded", True)) or (
        bool(spark.get("operator_seeded")) and cfg.get("owner_dm_on_operator_seed", True)
    )
    dm_sent = False
    dm_err = ""
    if should_dm:
        preview = re.sub(r"\s+", " ", solo_output).strip()[:600]
        dm_txt = (
            f"**[Curiosity Engine · Solo Synthesis · `{tid}`]**\n"
            f"Node: `{self_node}` · Source: `{spark.get('source')}` · Topic: `{meta['topic_tag']}` · "
            f"Grounded: `{'yes' if grounded else 'no'}`"
            + (f" · Scene: `#{wj_res.get('scene_id')}`" if wj_res.get("scene_id") else "")
            + f"\nTakeaway: {preview}"
        )
        dm_fn = owner_dm_sender or send_owner_curiosity_dm
        dm_sent, dm_err = dm_fn(dm_txt)

    return {
        "ok": True,
        "mode": "solo",
        "thread_id": tid,
        "status": "completed",
        "grounded": grounded,
        "ground_reason": ground_reason,
        "anchors": anchors,
        "journal_written": j_ok,
        "journal_error": j_err,
        "memory_promoted": mem_promoted,
        "memory_path": mem_path,
        "scene_id": wj_res.get("scene_id"),
        "reinstated_scene_id": wj_res.get("reinstated_scene_id"),
        "lora_trace_exported": bool(trace_res.get("ok") and not trace_res.get("skipped")),
        "owner_dm_sent": dm_sent,
        "owner_dm_error": dm_err,
        "proposals": harvested_proposals,
    }


# ── Main Curiosity Cycle Runner ──────────────────────────────────────────────

def maybe_run_curiosity_cycle(
    *,
    force: bool = False,
    target_peer: str = "auto",
    publish_fn: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    runner_fn: Callable[..., tuple] | None = None,
    journal_writer: Callable[[str], tuple[bool, str]] | None = None,
    owner_dm_sender: Callable[[str], tuple[bool, str]] | None = None,
    peers_summary_fn: Callable[[], dict[str, Any]] | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Execute one idle Curiosity Engine cycle (Peer-First MQTT dialogue, Solo P30 failback fallback)."""
    solo_plan: dict[str, Any] | None = None

    def _locked_claim_or_peer_dispatch() -> dict[str, Any] | None:
        nonlocal solo_plan
        cfg = load_curiosity_config()
        prof_name = cfg["profile"]
        prof = _effective_profile_spec(cfg)
        if not force and (cfg["paused"] or prof_name == "off" or prof["interval_sec"] <= 0):
            return {"ok": True, "skipped": True, "reason": f"curiosity_paused_or_off:{prof_name}"}

        d_cfg = swarm_dialogue.load_dialogue_config()
        if not force and d_cfg["dialogue_mode"] in ("off", "passive"):
            return {"ok": True, "skipped": True, "reason": f"dialogue_mode_{d_cfg['dialogue_mode']}"}

        now_ts = int(time.time())
        local_dt = now_dt or dt.datetime.now()
        state = swarm_protocol._read_json(_state_path(), {})
        last_run = int(state.get("last_run_at") or 0)
        last_yielded = int(state.get("last_yielded_at") or 0)
        self_node = swarm_protocol._local_node_id()
        # Deterministic per-node phase offset (0..300s) to prevent George & Hiram firing at the exact same second
        stagger = int(hashlib.sha256(f"curiosity:{self_node}".encode("utf-8")).hexdigest()[:4], 16) % 300

        if not force:
            # Polite 10-minute backoff if recently preempted by a higher-priority human/trade task
            if last_yielded and (now_ts - last_yielded) < 600:
                return {"ok": True, "skipped": True, "reason": "yield_backoff_active"}
            if last_run and (now_ts - last_run) < (int(prof["interval_sec"]) + stagger):
                return {"ok": True, "skipped": True, "reason": "interval_not_elapsed"}
            # Daily turn budget gate
            used_today = swarm_dialogue._daily_turns_used()
            if used_today >= int(prof["daily_turn_budget"]):
                return {"ok": True, "skipped": True, "reason": f"daily_budget_exhausted:{used_today}/{prof['daily_turn_budget']}"}
            # GPU idle dwell + FIFO backpressure gate
            gpu_ok, gpu_reason, _ = check_gpu_idle_dwell(int(prof["gpu_idle_dwell_sec"]))
            if not gpu_ok:
                return {"ok": True, "skipped": True, "reason": gpu_reason}

        # Circadian overnight check: outside waking hours, run at most ONE pre_sleep_reflection per night
        overnight_reflection = False
        w_start = int(cfg.get("waking_start_hour", 7))
        w_end = int(cfg.get("waking_end_hour", 23))
        circadian_night_key = _circadian_night_key(local_dt, w_start)
        if prof.get("circadian") and not force:
            hr = local_dt.hour
            in_waking = (w_start <= hr < w_end) if w_start < w_end else (hr >= w_start or hr < w_end)
            if not in_waking:
                if state.get("last_circadian_reflection_night") == circadian_night_key:
                    return {"ok": True, "skipped": True, "reason": "circadian_quiet_hours"}
                overnight_reflection = True

        # Ensure queue has fresh sparks if empty, then pop the next valid spark
        # (re-validating source_scene_id existence & prior thread closure before dispatch: SP-533C3F / #634).
        qdoc = _load_queue_doc()
        if not qdoc.get("pending"):
            mine_curiosity_sparks()
        prefer_non_ops = (str(state.get("last_spark_source") or "") == "ops_delta")
        spark = None
        for _ in range(12):
            cand = _pop_next_spark(prefer_non_ops=prefer_non_ops)
            if not cand:
                break
            drop_reason = ""
            # (a) If spark references a local source_scene_id, verify it still exists in recall.db (ro)
            src_sid = cand.get("source_scene_id")
            if src_sid is not None and str(src_sid).strip() != "":
                db_p = _recall_db_path()
                if db_p.is_file():
                    _con = None
                    try:
                        _con = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=3.0)
                        _con.execute("PRAGMA busy_timeout=3000")
                        _has_tbl = _con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scenes'").fetchone()
                        if _has_tbl:
                            _row = _con.execute("SELECT 1 FROM scenes WHERE scene_id = ? LIMIT 1", (int(src_sid),)).fetchone()
                            if not _row:
                                drop_reason = "stale_scene"
                    except Exception:
                        pass
                    finally:
                        if _con is not None:
                            try:
                                _con.close()
                            except Exception:
                                pass
            # (b) If spark carries a prior thread_id that already closed, drop instead of re-dispatching
            if not drop_reason and cand.get("thread_id"):
                _tidx = swarm_protocol._read_json(swarm_dialogue._threads_index_path(), {"threads": {}})
                _tmeta = (_tidx.get("threads") or {}).get(str(cand["thread_id"]))
                if isinstance(_tmeta, dict) and _tmeta.get("status") == "closed":
                    drop_reason = "thread_already_closed"
            if drop_reason:
                _record_spark_history(cand, {"status": drop_reason, "mode": "dropped"})
                continue
            spark = cand
            break
        if not spark:
            return {"ok": True, "skipped": True, "reason": "no_curiosity_sparks_available"}

        if overnight_reflection:
            spark["template"] = "pre_sleep_reflection"
            spark["topic_tag"] = "reflection"

        # Resolve peer-first availability
        import swarm_daemon  # noqa: E402
        summary = peers_summary_fn() if peers_summary_fn is not None else swarm_daemon.summarize_peers_and_recommendations()
        chosen_peer = ""
        req_peer = (target_peer or spark.get("peer") or "auto").strip()
        if cfg.get("peer_first", True):
            peers = list(summary.get("peers") or [])
            idle_peers = [
                p for p in peers
                if str(p.get("state") or "").lower() == "online"
                and str(p.get("node_id") or "").lower() != self_node.lower()
                and int(p.get("active_tasks_count") or 0) == 0
            ]
            if req_peer and req_peer.lower() != "auto":
                canon = swarm_protocol.resolve_peer_canonical_id(req_peer)
                for p in idle_peers:
                    if str(p.get("node_id") or "").lower() == canon.lower():
                        chosen_peer = str(p["node_id"])
                        break
            elif idle_peers:
                rec_heavy = str(summary.get("recommended_heavy_peer") or "")
                chosen_peer = rec_heavy if any(str(p.get("node_id")) == rec_heavy for p in idle_peers) else str(idle_peers[0]["node_id"])

            if chosen_peer and not force and _has_open_curiosity_thread(chosen_peer):
                _requeue_spark(spark, reason="peer_thread_already_open")
                return {"ok": True, "skipped": True, "reason": f"open_curiosity_thread_exists:{chosen_peer}"}

        # Path A: Peer-First mTLS MQTT Dialogue
        if chosen_peer:
            tpl_name = str(spark.get("template") or "hypothesis_debate")
            tpl_def = (swarm_dialogue.load_templates().get("templates") or {}).get(tpl_name) or {}
            intent = str(tpl_def.get("intent") or "debate")
            urgency = "batch" if overnight_reflection else str(tpl_def.get("urgency") or "wake")
            max_msgs = int(tpl_def.get("default_max_messages") or 6)
            sender_framing = str(tpl_def.get("sender_prompt") or "").format(self_node=self_node, peer=chosen_peer)
            msg = (
                f"[Curiosity Spark · {spark.get('source')} · `{spark.get('spark_id')}`]\n"
                f"{spark['topic']}\n\n"
                f"Protocol ({tpl_name}): {sender_framing}"
            )
            payload = swarm_dialogue.build_dialogue_payload(
                message=msg,
                to=chosen_peer,
                agent=self_node,
                template=tpl_name,
                intent=intent,
                urgency=urgency,
                turn_index=1,
                max_thread_messages=max_msgs,
                topic_tag=str(spark.get("topic_tag") or "curiosity"),
                context_refs=spark.get("context_refs") or [],
            )
            payload["meta"] = {
                "is_curiosity": True,
                "spark_id": spark["spark_id"],
                "spark_source": spark["source"],
                "source_scene_id": spark.get("source_scene_id"),
                "source_scene_node": self_node if spark.get("source_scene_id") else "",
                "operator_seeded": bool(spark.get("operator_seeded")),
            }
            rctx = swarm_daemon._resolve_ring_for_peer(chosen_peer)
            rid = str(rctx.get("ring_id") or "").upper()
            cid = str(rctx.get("slug") or "blue-lodge")
            brk = str(rctx.get("broker_url") or "127.0.0.1:1883")
            base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
            topic = f"{base}/agent/direct/{chosen_peer}"

            pub = publish_fn or swarm_daemon.mqtt_publish_signed
            ok_pub, signed = pub(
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
            if ok_pub:
                _stamp_spark_cooldown(str(spark.get("fingerprint") or ""), now_ts)
                srec = dict(signed)
                srec.setdefault("sender", self_node)
                srec["meta"] = payload["meta"]
                swarm_dialogue.record_dialogue_turn(direction="outbound", frame=srec, ring_id=rid, topic=topic, channel="direct")
                patch_st: dict[str, Any] = {
                    "last_run_at": now_ts,
                    "last_mode": "peer_mqtt",
                    "last_peer": chosen_peer,
                    "last_thread_id": payload["thread_id"],
                    "last_spark_source": str(spark.get("source") or ""),
                }
                if overnight_reflection:
                    patch_st["last_circadian_reflection_night"] = circadian_night_key
                _update_state(patch_st)
                out = {
                    "ok": True,
                    "mode": "peer_mqtt",
                    "status": "dispatched_peer",
                    "peer": chosen_peer,
                    "ring_id": rid,
                    "thread_id": payload["thread_id"],
                    "spark_id": spark["spark_id"],
                    "template": tpl_name,
                    "topic_tag": payload["topic_tag"],
                }
                _record_spark_history(spark, out)
                return out
            # Publish failed -> fall through to solo if enabled, else requeue
            if not cfg.get("solo_fallback", True):
                _requeue_spark(spark, reason="mqtt_publish_failed")
                return {"ok": False, "error": "mqtt_publish_failed", "spark_id": spark["spark_id"]}

        # Path B: Solo Contemplation Fallback — hand off outside short-held flock!
        if not cfg.get("solo_fallback", True):
            _requeue_spark(spark, reason="no_idle_peer")
            return {"ok": True, "skipped": True, "reason": "no_idle_peer_and_solo_disabled"}

        solo_plan = {
            "spark": spark,
            "self_node": self_node,
            "d_cfg": d_cfg,
            "now_ts": now_ts,
            "local_dt": local_dt,
            "overnight_reflection": overnight_reflection,
            "circadian_night_key": circadian_night_key,
        }
        return None

    # Short-held non-blocking flock: ONLY protects spark claim + fast peer MQTT publish.
    # Long-running solo contemplation executes outside flock under _DIALOGUE_EXEC_LOCK so
    # concurrent CLI/API callers are never blocked for 10+ minutes.
    lock_path = _swarm_dir() / ".curiosity_cycle.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        try:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": True, "reason": "curiosity_cycle_already_running"}
        try:
            quick_res = _locked_claim_or_peer_dispatch()
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    if quick_res is not None:
        return quick_res
    assert solo_plan is not None

    spark = solo_plan["spark"]
    self_node = solo_plan["self_node"]
    d_cfg = solo_plan["d_cfg"]
    now_ts = solo_plan["now_ts"]
    local_dt = solo_plan["local_dt"]
    overnight_reflection = solo_plan["overnight_reflection"]

    # Respect single-flight dialogue/curiosity serialization on 1-slot local GPUs
    sf_acquired = False
    if runner_fn is None:
        sf_acquired = swarm_dialogue._DIALOGUE_EXEC_LOCK.acquire(blocking=False)
        if not sf_acquired:
            _requeue_spark(spark, reason="dialogue_single_flight_busy")
            return {"ok": True, "skipped": True, "reason": "dialogue_single_flight_busy", "requeued": True}

    import swarm_daemon  # noqa: E402
    max_r_turns = int(d_cfg.get("max_react_turns_per_reply", 200))
    solo_obj = (
        f"[Autonomous Solo Curiosity Exploration · spark={spark['spark_id']} · source={spark['source']}]\n"
        f"{spark['topic']}\n\n"
        f"No idle peer is currently available on the Swarm, so explore this openly and thoroughly on your own. "
        f"You have your full internal ReAct research budget (up to {max_r_turns} tool turns) — take the time to "
        f"inspect files, query recall/journal, search the web, and empirically verify hypotheses before synthesizing. "
        f"Ground every claim with explicit commit:, file:, scene:, or url: anchors and produce a durable, reusable synthesis."
    )
    run_fn = runner_fn or swarm_daemon._run_local_react_task
    dlg_prio = int(d_cfg.get("lease_priority", 30))
    reply_wall = int(d_cfg.get("reply_timeout_sec", 1200))
    solo_task_id = f"cur_{spark['spark_id']}"
    tracked = False
    try:
        if runner_fn is None:
            with swarm_daemon._RUNNING_TASKS_LOCK:
                swarm_daemon._RUNNING_SWARM_TASKS[solo_task_id] = {
                    "endpoint_id": "slot_0",
                    "task_id": solo_task_id,
                    "node_id": self_node,
                    "priority": dlg_prio,
                    "raw_priority": dlg_prio,
                    "relationship": "curiosity",
                    "state": "RUNNING (curiosity · failback)",
                    "ttl_remaining_sec": reply_wall,
                }
                tracked = True
        res_tuple = run_fn(
            task_id=solo_task_id,
            sender=self_node,
            ring_id="",
            objective=solo_obj,
            profile="social+ops",
            max_turns=max_r_turns,
            timeout_sec=reply_wall,
            next_hop_ttl=0,
            reply_channel="",
            execution_class="failback",
            stall_timeout_sec=min(240, reply_wall),
            max_wall_sec=reply_wall,
            failback_grace_sec=10,
            priority=dlg_prio,
        )
    finally:
        if tracked:
            with swarm_daemon._RUNNING_TASKS_LOCK:
                swarm_daemon._RUNNING_SWARM_TASKS.pop(solo_task_id, None)
        if sf_acquired:
            swarm_dialogue._DIALOGUE_EXEC_LOCK.release()

    if len(res_tuple) >= 6:
        ok_run, run_status, solo_out, run_err, _det, _ck = res_tuple[:6]
    else:
        ok_run, solo_out, run_err, _det = res_tuple[:4]
        run_status = "completed" if ok_run else "failed"

    if run_status == "yielded_to_origin":
        _requeue_spark(spark, reason="preempted_higher_priority")
        _update_state({"last_yielded_at": now_ts})
        return {"ok": False, "status": "yielded_to_origin", "mode": "solo", "spark_id": spark["spark_id"], "requeued": True}

    if not ok_run or not str(solo_out or "").strip():
        # Crash/timeout-safe requeue (up to 2 retries) without burning 24h spark cooldown!
        retries = int(spark.get("retry_count") or 0) + 1
        if retries <= 2:
            spark["retry_count"] = retries
            _requeue_spark(spark, reason=f"solo_retry_{retries}:{run_status}")
            return {"ok": False, "status": run_status, "mode": "solo", "spark_id": spark["spark_id"], "error": run_err or "solo_failed", "requeued": True}
        _stamp_spark_cooldown(str(spark.get("fingerprint") or ""), now_ts)
        return {"ok": False, "status": run_status, "mode": "solo", "spark_id": spark["spark_id"], "error": run_err or "solo_failed", "requeued": False}

    _stamp_spark_cooldown(str(spark.get("fingerprint") or ""), now_ts)
    cons = _consolidate_solo_curiosity(
        spark=spark,
        solo_output=str(solo_out).strip(),
        journal_writer=journal_writer,
        owner_dm_sender=owner_dm_sender,
    )
    try:
        swarm_dialogue.check_and_consume_budget(peer=f"solo:{self_node}", dry_run=False)
    except Exception:
        pass
    patch_st = {
        "last_run_at": now_ts,
        "last_mode": "solo",
        "last_thread_id": cons.get("thread_id", ""),
        "last_spark_source": str(spark.get("source") or ""),
    }
    if overnight_reflection:
        patch_st["last_circadian_reflection_night"] = str(solo_plan.get("circadian_night_key") or _circadian_night_key(local_dt, int(cfg.get("waking_start_hour", 7))))
    _update_state(patch_st)
    _record_spark_history(spark, cons)
    return {**cons, "spark_id": spark["spark_id"]}


def get_curiosity_status() -> dict[str, Any]:
    raw_stored = swarm_protocol._read_json(_config_path(), {})
    cfg = load_curiosity_config()
    warnings: list[str] = []
    if isinstance(raw_stored, dict) and raw_stored.get("profile"):
        raw_p = str(raw_stored.get("profile")).strip().lower()
        if raw_p not in SCHEDULE_PROFILES:
            warnings.append(f"Unknown stored profile '{raw_p}' coerced to '{cfg['profile']}'")
    prof = _effective_profile_spec(cfg)
    state = swarm_protocol._read_json(_state_path(), {})
    qdoc = _load_queue_doc()
    gpu_ok, gpu_reason, gpu_idle_sec = check_gpu_idle_dwell(int(prof["gpu_idle_dwell_sec"]))
    trace_count, traces = _read_traces_snapshot(limit=10)
    tpath = _lora_traces_path()
    return {
        "ok": True,
        "profile": cfg["profile"],
        "profiles": SCHEDULE_PROFILES,
        "effective_profile": prof,
        "config": cfg,
        "config_warnings": warnings,
        "state": state,
        "gpu_idle_ready": gpu_ok,
        "gpu_idle_reason": gpu_reason,
        "gpu_idle_sec": gpu_idle_sec,
        "daily_turns_used": swarm_dialogue._daily_turns_used(),
        "daily_turn_budget": int(prof["daily_turn_budget"]),
        "pending_count": len(qdoc.get("pending") or []),
        "pending": (qdoc.get("pending") or [])[:20],
        "history": (qdoc.get("history") or [])[:15],
        "lora_trace_count": trace_count,
        "lora_trace_path": str(tpath),
        "recent_traces": traces,
    }
