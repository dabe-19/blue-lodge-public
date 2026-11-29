#!/usr/bin/env python3
"""Blue Lodge Sovereign Swarm — Closed-Loop Proposal Arbitration, Tier A/B Policy & AGY Worker Guardrails.

Turns grounded `[SWARM_PROPOSAL]` blocks discovered during idle peer/solo explorations into
deduplicated, arbitrated Gitea issues and policy-gated remediation tasks:

1. Structured `[SWARM_PROPOSAL]...[/SWARM_PROPOSAL]` extraction + path & denylist validation.
2. Dual-Master Canonical Gitea Authority & Fingerprint Arbitration:
   - Deterministically elects a single canonical Gitea host for shared Heartwood proposals
     across mutual rings (e.g. George on CDE5B709 + Hiram on C6D3C88F) so issues are NEVER
     split or duplicated across nodes.
   - Non-authority nodes forward proposals over signed mTLS MQTT (`proposal/submit/<authority>`).
   - Multi-Gitea guilds use `proposal_fp` + `proposal/claim` / `proposal/opened` arbitration.
   - Existing open/recent issues matching `proposal_fp` (or >= 0.70 Jaccard overlap on files +
     title tokens) receive a corroboration comment instead of creating a duplicate issue.
3. Policy Gate (Tier B default vs web/CLI-toggleable Tier A):
   - Tier B: Mints `SP-XXXXXX` accept key, creates Gitea issue labeled `swarm-proposal`,
     `needs-triage` (NEVER `remediate`, so `remediation_gitea_intake` cannot grab it prematurely),
     and dispatches a structured Owner Discord DM (`accept SP-XXXXXX [lodge|agy]`, `reject SP-XXXXXX`).
   - Tier A (opt-in toggle): Auto-enqueues remediation ONLY when `auto_remediate_tier_a=True`,
     empirical repro is verified (when `tier_a_require_repro=True`), zero denylisted core files
     are targeted, daily Tier A cap is not exceeded, and FIFO IPC is not under BACKPRESSURE.
     Inherits the node's global `remediation_apply_mode` (`propose` vs `auto`).
4. Optional AGY (`agy`) CLI Worker Guardrails:
   - Purely opt-in (`agy_enabled=False`, `default_worker_backend="lodge"`).
   - Enforces daily run cap (`agy_max_runs_per_day`), cooldown (`agy_cooldown_sec`), effort,
     timeout, and sandbox-exec toggles, with clean fallback to local `lodge` on `auto`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

LODGE_DIR = Path(os.environ.get("LODGE_DIR", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(LODGE_DIR / "lib" / "agents"))

import swarm_protocol  # noqa: E402

PROPOSAL_KEY_RE = re.compile(r"^SP-[0-9A-F]{6}$")
PROPOSAL_BLOCK_RE = re.compile(r"\[SWARM_PROPOSAL\]\s*(.*?)\s*\[/SWARM_PROPOSAL\]", re.S | re.I)
SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")

VALID_SEVERITIES = ("low", "normal", "high")
VALID_TARGET_KINDS = ("heartwood", "ecotype", "module")
VALID_WORKER_BACKENDS = ("lodge", "agy", "auto")
VALID_AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_AGY_MODEL = "gemini-4-neon-high"
SAFE_AGY_MODEL_RE = re.compile(r"^[A-Za-z0-9._() /-]{1,80}$")

KNOWN_AGY_MODELS: tuple[dict[str, str], ...] = (
    {"slug": "gemini-4-neon-high", "label": "Gemini 4 Neon (High) [Default]"},
    {"slug": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
    {"slug": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"slug": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
    {"slug": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
    {"slug": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
    {"slug": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
    {"slug": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (Medium)"},
    {"slug": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
    {"slug": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
)

_AGY_MODEL_ALIASES: dict[str, str] = {
    "neon": "gemini-4-neon-high",
    "neon-high": "gemini-4-neon-high",
    "neon high": "gemini-4-neon-high",
    "gemini-4-neon": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "neon xhigh": "gemini-4-neon-xhigh",
    "neon-extra": "gemini-4-neon-xhigh",
    "neon-medium": "gemini-4-neon-medium",
    "neon medium": "gemini-4-neon-medium",
    "neon-low": "gemini-4-neon-low",
    "neon low": "gemini-4-neon-low",
    "carbon": "gemini-4-carbon-high",
    "carbon-high": "gemini-4-carbon-high",
    "carbon high": "gemini-4-carbon-high",
    "carbon-medium": "gemini-4-carbon-medium",
    "carbon medium": "gemini-4-carbon-medium",
    "carbon-low": "gemini-4-carbon-low",
    "carbon low": "gemini-4-carbon-low",
    "hydrogen": "gemini-4-hydrogen-high",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "hydrogen high": "gemini-4-hydrogen-high",
    "hydrogen-xhigh": "gemini-4-hydrogen-xhigh",
    "hydrogen xhigh": "gemini-4-hydrogen-xhigh",
    "hydrogen-medium": "gemini-4-hydrogen-medium",
    "hydrogen medium": "gemini-4-hydrogen-medium",
    "hydrogen-low": "gemini-4-hydrogen-low",
    "hydrogen low": "gemini-4-hydrogen-low",
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator (neon)": "gemini-pro-orchestrator-neon",
    "orchestrator-carbon": "gemini-pro-orchestrator",
    "orchestrator (carbon)": "gemini-pro-orchestrator",
}


def normalize_agy_model(raw: str | None, *, fallback: str = DEFAULT_AGY_MODEL) -> str:
    """Resolve friendly aliases (e.g. 'neon high', 'neon-xhigh') or validate an explicit AGY model slug."""
    txt = str(raw or "").strip()
    if not txt:
        return fallback
    alias = _AGY_MODEL_ALIASES.get(txt.lower())
    if alias:
        return alias
    if SAFE_AGY_MODEL_RE.fullmatch(txt):
        return txt
    return fallback

# Mirrors remediation.sh denylisted core paths — Tier A auto-remediation NEVER touches these
DENYLIST_PREFIXES = (
    "lib/core/react",
    "lib/core/agent",
    "lib/comms/discord_bridge.sh",
    "lib/comms/web.sh",
    ".george/keys.conf",
    ".george/finance/trading_policy.json",
    ".env",
)

DEFAULT_PROPOSAL_CONFIG: dict[str, Any] = {
    "enabled": True,
    "auto_remediate_tier_a": False,
    "tier_a_require_repro": True,
    "tier_a_max_per_day": 2,
    "default_worker_backend": "lodge",
    "canonical_gitea_owner": "auto",
    # Antigravity CLI worker guardrails (enabled by default for explicit `accept ... agy`;
    # default_worker_backend remains "lodge" unless changed by operator)
    "agy_enabled": True,
    "agy_model": DEFAULT_AGY_MODEL,
    "agy_max_runs_per_day": 6,
    "agy_cooldown_sec": 300,
    "agy_timeout_sec": 1200,
    "agy_effort": "high",
    "agy_sandbox_exec": True,
    "jaccard_dedup_cutoff": 0.70,
}

_STOP_TOKENS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "when", "only",
    "fix", "add", "update", "bug", "issue", "check", "test", "tests", "missing",
})


# ── Storage Paths ────────────────────────────────────────────────────────────

def _swarm_dir() -> Path:
    d = swarm_protocol._swarm_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _config_path() -> Path:
    return _swarm_dir() / "proposal_config.json"


def _proposals_path() -> Path:
    return _swarm_dir() / "proposals.json"


def _agy_usage_path() -> Path:
    return _swarm_dir() / "agy_usage.json"


def _claims_path() -> Path:
    return _swarm_dir() / "proposal_claims.json"


# ── Config & AGY Detection / Guardrails ──────────────────────────────────────

def detect_agy_binary() -> str:
    """Locate optional `agy` CLI binary without failing on Termux/headless nodes."""
    env_bin = os.environ.get("REMEDIATION_AGY_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    for cand in (
        shutil.which("agy") or "",
        str(Path.home() / ".gemini" / "bin" / "agy"),
        "/usr/local/bin/agy",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _validate_proposal_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_PROPOSAL_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    for bk in ("enabled", "auto_remediate_tier_a", "tier_a_require_repro", "agy_enabled", "agy_sandbox_exec"):
        if bk in raw:
            v = raw[bk]
            cfg[bk] = (v.strip().lower() in ("1", "true", "yes", "on")) if isinstance(v, str) else bool(v)
    wb = str(raw.get("default_worker_backend") or cfg["default_worker_backend"]).strip().lower()
    if wb in VALID_WORKER_BACKENDS:
        cfg["default_worker_backend"] = wb
    eff = str(raw.get("agy_effort") or cfg["agy_effort"]).strip().lower()
    if eff in VALID_AGY_EFFORTS:
        cfg["agy_effort"] = eff
    if "agy_model" in raw:
        cfg["agy_model"] = normalize_agy_model(raw.get("agy_model"), fallback=cfg["agy_model"])
    owner = str(raw.get("canonical_gitea_owner") or cfg["canonical_gitea_owner"]).strip()
    if owner and (owner.lower() == "auto" or re.fullmatch(r"[A-Za-z0-9._-]{1,48}", owner)):
        cfg["canonical_gitea_owner"] = owner
    int_bounds = {
        "tier_a_max_per_day": (0, 20),
        "agy_max_runs_per_day": (0, 25),
        "agy_cooldown_sec": (0, 86400),
        "agy_timeout_sec": (120, 3600),
    }
    for k, (lo, hi) in int_bounds.items():
        if k in raw:
            try:
                cfg[k] = max(lo, min(hi, int(raw[k])))
            except (TypeError, ValueError):
                pass
    if "jaccard_dedup_cutoff" in raw:
        try:
            cfg["jaccard_dedup_cutoff"] = max(0.4, min(0.95, float(raw["jaccard_dedup_cutoff"])))
        except (TypeError, ValueError):
            pass
    return cfg


def load_proposal_config() -> dict[str, Any]:
    return _validate_proposal_config(swarm_protocol._read_json(_config_path(), {}))


def update_proposal_config(patch: dict[str, Any]) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        cur = swarm_protocol._read_json(_config_path(), {})
        merged = dict(DEFAULT_PROPOSAL_CONFIG)
        if isinstance(cur, dict):
            merged.update(cur)
        for k, v in (patch or {}).items():
            if k in DEFAULT_PROPOSAL_CONFIG:
                merged[k] = v
        clean = _validate_proposal_config(merged)
        swarm_protocol._atomic_write_json(_config_path(), clean)
        return clean

    return swarm_protocol._with_lock("proposal_config", _op)


def _agy_usage_today(now_ts: int | None = None) -> tuple[int, int]:
    """Return (runs_in_last_24h, last_run_ts)."""
    ts = int(time.time()) if now_ts is None else int(now_ts)
    doc = swarm_protocol._read_json(_agy_usage_path(), {"runs": []})
    runs = [r for r in (doc.get("runs") or []) if ts - int(r.get("ts") or 0) < 86400]
    last_ts = max((int(r.get("ts") or 0) for r in runs), default=0)
    return len(runs), last_ts


def check_agy_guardrails(*, cfg: dict[str, Any] | None = None, now_ts: int | None = None) -> tuple[bool, str, dict[str, Any]]:
    """Verify optional AGY worker is enabled, installed, and within daily/cooldown guardrails."""
    c = cfg or load_proposal_config()
    ts = int(time.time()) if now_ts is None else int(now_ts)
    agy_bin = detect_agy_binary()
    used, last_ts = _agy_usage_today(ts)
    cap = int(c.get("agy_max_runs_per_day", 3))
    cd = int(c.get("agy_cooldown_sec", 1800))
    info = {
        "agy_enabled": bool(c.get("agy_enabled", True)),
        "agy_bin": agy_bin,
        "agy_model": normalize_agy_model(c.get("agy_model"), fallback=DEFAULT_AGY_MODEL),
        "runs_24h": used,
        "max_runs_per_day": cap,
        "cooldown_sec": cd,
        "cooldown_remaining_sec": max(0, cd - (ts - last_ts)) if last_ts else 0,
    }
    if not info["agy_enabled"]:
        return False, "agy_disabled_in_policy", info
    if not agy_bin:
        return False, "agy_binary_not_found", info
    if cap <= 0 or used >= cap:
        return False, f"agy_daily_cap_reached:{used}/{cap}", info
    if last_ts and cd > 0 and (ts - last_ts) < cd:
        return False, f"agy_cooldown_active:{cd - (ts - last_ts)}s", info
    return True, "ok", info


def record_agy_usage(task_id: str, proposal_key: str = "") -> dict[str, Any]:
    now_ts = int(time.time())

    def _op() -> dict[str, Any]:
        doc = swarm_protocol._read_json(_agy_usage_path(), {"runs": []})
        runs = [r for r in (doc.get("runs") or []) if now_ts - int(r.get("ts") or 0) < 86400 * 2]
        runs.append({"ts": now_ts, "task_id": task_id, "proposal_key": proposal_key})
        doc["runs"] = runs[-100:]
        swarm_protocol._atomic_write_json(_agy_usage_path(), doc)
        return doc

    return swarm_protocol._with_lock("agy_usage", _op)


def _tier_a_runs_today(now_ts: int | None = None) -> int:
    ts = int(time.time()) if now_ts is None else int(now_ts)
    doc = _load_proposals_doc()
    cnt = 0
    for p in (doc.get("proposals") or {}).values():
        if p.get("approved_by") == "tier_a_auto" and ts - int(p.get("approved_at") or 0) < 86400:
            cnt += 1
    return cnt


# ── Proposal Parsing, Fingerprinting & Validation ────────────────────────────

def _sanitize_rel_file(raw: str) -> str:
    s = raw.strip().strip("`'\"()[]")
    if s.startswith("file:"):
        s = s[5:]
    s = s.split(":", 1)[0].strip()
    if not s or s.startswith("/") or ".." in s.split("/") or not SAFE_REL_PATH_RE.fullmatch(s):
        return ""
    return s


def _is_denylisted_file(path: str) -> bool:
    norm = path.lstrip("./")
    return any(norm == pref or norm.startswith(pref) for pref in DENYLIST_PREFIXES)


def _title_tokens(title: str) -> set[str]:
    toks = re.findall(r"[a-z0-9_]{3,}", (title or "").lower())
    return {t for t in toks if t not in _STOP_TOKENS}


def compute_proposal_fingerprint(target_kind: str, files: list[str], title: str) -> str:
    norm_files = ",".join(sorted({f.lower() for f in files if f}))
    norm_toks = ",".join(sorted(_title_tokens(title))[:8])
    raw = f"{(target_kind or 'heartwood').lower()}|{norm_files}|{norm_toks}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _jaccard_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return (inter / union) if union else 0.0


def extract_proposals_from_turns(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse and validate structured `[SWARM_PROPOSAL]...[/SWARM_PROPOSAL]` blocks from thread turns."""
    out: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    for t in turns:
        msg = str(t.get("message") or "")
        for m in PROPOSAL_BLOCK_RE.finditer(msg):
            body = m.group(1)
            fields: dict[str, str] = {}
            cur_key = ""
            for ln in body.splitlines():
                kv = re.match(r"^\s*([a-zA-Z_]+)\s*:\s*(.*)$", ln)
                if kv:
                    cur_key = kv.group(1).strip().lower()
                    fields[cur_key] = kv.group(2).strip()
                elif cur_key and ln.strip():
                    fields[cur_key] = (fields.get(cur_key, "") + " " + ln.strip()).strip()
            title = fields.get("title", "").strip()[:180]
            if len(title) < 8:
                continue
            sev = fields.get("severity", "normal").strip().lower()
            if sev not in VALID_SEVERITIES:
                sev = "normal"
            tkind = fields.get("target_kind", "heartwood").strip().lower()
            if tkind not in VALID_TARGET_KINDS:
                tkind = "heartwood"
            raw_files = re.split(r"[,\s]+", fields.get("files", ""))
            clean_files = []
            for rf in raw_files:
                cf = _sanitize_rel_file(rf)
                if cf and cf not in clean_files:
                    clean_files.append(cf)
            clean_files = clean_files[:12]
            repro_raw = fields.get("repro_verified", "false").strip().lower()
            repro_verified = repro_raw in ("true", "yes", "1", "passed", "verified")
            repro_cmd = fields.get("repro_cmd", "").strip()[:400]
            repro_summary = fields.get("repro_summary", "").strip()[:800]
            rec_fix = fields.get("recommended_fix", "").strip()[:1200]
            # Empirical verification integrity: repro_verified requires an actual repro_cmd or repro_summary
            if repro_verified and not (repro_cmd or len(repro_summary) >= 20):
                repro_verified = False
            fp = compute_proposal_fingerprint(tkind, clean_files, title)
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            denylisted = [f for f in clean_files if _is_denylisted_file(f)]
            out.append({
                "proposal_fp": fp,
                "title": title,
                "severity": sev,
                "target_kind": tkind,
                "files": clean_files,
                "denylisted_files": denylisted,
                "repro_verified": repro_verified,
                "repro_cmd": repro_cmd,
                "repro_summary": repro_summary,
                "recommended_fix": rec_fix,
                "proposed_by": str(t.get("sender") or swarm_protocol._local_node_id()),
            })
    return out


# ── Local Gitea REST Helper (Pure Stdlib, Zero Extra Deps) ───────────────────

def _load_gitea_conf() -> dict[str, str]:
    conf = {
        "url": os.environ.get("GITEA_URL", "").strip(),
        "token": os.environ.get("GITEA_TOKEN", "").strip(),
        "user": os.environ.get("GITEA_USER", "").strip() or "george",
        "repo": os.environ.get("GITEA_REPO", "").strip() or "blue-lodge",
    }
    cf = swarm_protocol._george_dir() / "gitea.conf"
    if cf.is_file():
        for ln in cf.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r'^\s*(GITEA_[A-Z_]+)\s*=\s*"?([^"#\n]*)"?', ln)
            if not m:
                continue
            k, v = m.group(1), m.group(2).strip()
            if k == "GITEA_URL" and not conf["url"]:
                conf["url"] = v
            elif k == "GITEA_TOKEN" and not conf["token"]:
                conf["token"] = v
            elif k == "GITEA_USER" and v:
                conf["user"] = v
            elif k == "GITEA_REPO" and v:
                conf["repo"] = v
    if not conf["url"]:
        conf["url"] = "http://127.0.0.1:3088"
    return conf


def is_local_gitea_online(*, timeout: float = 2.0) -> bool:
    if os.environ.get("_LODGE_TESTING") == "1" or os.environ.get("LODGE_TEST_MODE") == "1":
        return os.environ.get("SWARM_PROPOSALS_TEST_GITEA_ONLINE", "0") == "1"
    conf = _load_gitea_conf()
    if not conf.get("token"):
        return False
    try:
        req = urllib.request.Request(
            f"{conf['url'].rstrip('/')}/api/v1/version",
            headers={"Authorization": f"token {conf['token']}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _gitea_request(method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 8.0) -> tuple[bool, Any]:
    conf = _load_gitea_conf()
    if not conf.get("token"):
        return False, "gitea_token_missing"
    url = f"{conf['url'].rstrip('/')}/api/v1/repos/{conf['user']}/{conf['repo']}{path}"
    headers = {
        "Authorization": f"token {conf['token']}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return True, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            body = str(exc)
        return False, f"http_{exc.code}:{body}"
    except Exception as exc:
        return False, str(exc)[:200]


def _gitea_ensure_labels(names: list[str]) -> list[int]:
    """Ensure Gitea labels exist and return their numeric IDs."""
    ok, existing = _gitea_request("GET", "/labels?limit=100")
    if not ok or not isinstance(existing, list):
        return []
    by_name = {str(x.get("name") or "").lower(): int(x.get("id") or 0) for x in existing if isinstance(x, dict)}
    colors = {
        "swarm-proposal": "#6366f1",
        "needs-triage": "#f59e0b",
        "repro-verified": "#10b981",
        "remediate": "#ef4444",
        "george-queued": "#0ea5e9",
    }
    ids: list[int] = []
    for nm in names:
        low = nm.lower()
        if low in by_name and by_name[low] > 0:
            ids.append(by_name[low])
            continue
        ok_c, created = _gitea_request("POST", "/labels", {"name": nm, "color": colors.get(low, "#64748b")})
        if ok_c and isinstance(created, dict) and int(created.get("id") or 0) > 0:
            ids.append(int(created["id"]))
    return ids


def _gitea_find_duplicate_issue(proposal_fp: str) -> dict[str, Any] | None:
    """Query Gitea open + recent closed swarm-proposal issues for matching [proposal_fp:<fp>]."""
    marker = f"[proposal_fp:{proposal_fp}]"
    for state in ("open", "closed"):
        ok, issues = _gitea_request("GET", f"/issues?state={state}&labels=swarm-proposal&limit=50")
        if not ok or not isinstance(issues, list):
            continue
        for iss in issues:
            if not isinstance(iss, dict):
                continue
            body = str(iss.get("body") or "")
            if marker in body:
                if state == "open":
                    return iss
                # Ignore issues closed > 7 days ago so recurring regressions can reopen cleanly
                closed_at = str(iss.get("closed_at") or iss.get("updated_at") or "")
                try:
                    cdt = dt.datetime.fromisoformat(closed_at.replace("Z", "+00:00"))
                    if (dt.datetime.now(dt.timezone.utc) - cdt).total_seconds() < 7 * 86400:
                        return iss
                except Exception:
                    return iss
    return None


def _gitea_create_proposal_issue(prop: dict[str, Any]) -> tuple[bool, int | None, str]:
    """Create a Gitea issue labeled `swarm-proposal`, `needs-triage` (NEVER `remediate`!)."""
    labels = ["swarm-proposal", "needs-triage"]
    if prop.get("repro_verified"):
        labels.append("repro-verified")
    label_ids = _gitea_ensure_labels(labels)
    files_md = "\n".join(f"- `{f}`" for f in (prop.get("files") or [])) or "- _(not specified)_"
    body = (
        f"## Sovereign Swarm Proposal (`{prop['accept_key']}`)\n\n"
        f"- **Proposal Fingerprint:** `[proposal_fp:{prop['proposal_fp']}]`\n"
        f"- **Thread:** `{prop.get('thread_id') or '-'}` (Ring: `{prop.get('ring_id') or '-'}`)\n"
        f"- **Proposed By:** `{prop.get('proposed_by') or '-'}`\n"
        f"- **Severity:** `{prop.get('severity', 'normal')}` · **Target:** `{prop.get('target_kind', 'heartwood')}`\n"
        f"- **Empirical Repro Verified:** `{'YES' if prop.get('repro_verified') else 'NO'}`\n\n"
        f"### Cited Files\n{files_md}\n\n"
        f"### Empirical Verification\n"
        f"- **Command:** `{prop.get('repro_cmd') or 'none'}`\n"
        f"- **Observed Result:** {prop.get('repro_summary') or '_No repro summary provided._'}\n\n"
        f"### Recommended Bounded Fix\n{prop.get('recommended_fix') or '_See linked swarm thread._'}\n\n"
        f"---\n"
        f"_Tier B gated: run `accept {prop['accept_key']}` (or `accept {prop['accept_key']} agy`) in Discord, "
        f"`/swarm proposals accept {prop['accept_key']}`, or click **Accept** in george-web Fabric Console Tab 5._\n"
    )
    payload: dict[str, Any] = {
        "title": f"[Swarm Proposal] {prop['title']}"[:200],
        "body": body,
    }
    if label_ids:
        payload["labels"] = label_ids
    ok, resp = _gitea_request("POST", "/issues", payload)
    if ok and isinstance(resp, dict) and int(resp.get("number") or 0) > 0:
        return True, int(resp["number"]), str(resp.get("html_url") or "")
    return False, None, str(resp)


def _gitea_comment_issue(issue_num: int, comment: str) -> bool:
    ok, _ = _gitea_request("POST", f"/issues/{int(issue_num)}/comments", {"body": comment})
    return ok


def _gitea_add_labels(issue_num: int, names: list[str]) -> bool:
    lids = _gitea_ensure_labels(names)
    if not lids:
        return False
    ok, _ = _gitea_request("POST", f"/issues/{int(issue_num)}/labels", {"labels": lids})
    return ok


def _gitea_close_issue(issue_num: int, comment: str = "") -> bool:
    if comment:
        _gitea_comment_issue(issue_num, comment)
    ok, _ = _gitea_request("PATCH", f"/issues/{int(issue_num)}", {"state": "closed"})
    return ok


# ── Dual-Master Canonical Gitea Authority & Arbitration ──────────────────────

def _has_discord_owner_configured() -> bool:
    try:
        sys.path.insert(0, str(LODGE_DIR / "lib" / "comms"))
        import escalation  # noqa: E402
        return escalation.discord_configured()
    except Exception:
        return bool(os.environ.get("DISCORD_BOT_TOKEN") and (os.environ.get("DISCORD_OWNER_ID") or os.environ.get("DISCORD_OWNER_IDS")))


def resolve_canonical_authority(
    *,
    target_kind: str = "heartwood",
    thread_ring_id: str = "",
    peers_summary: dict[str, Any] | None = None,
    cfg: dict[str, Any] | None = None,
    local_gitea_online: bool | None = None,
    local_discord_owner: bool | None = None,
) -> dict[str, Any]:
    """Deterministically elect ONE canonical Gitea authority node across multi-master rings.

    Prevents dual-master splits (e.g. George master of CDE5B709 AND Hiram master of C6D3C88F):
      1. Ecotype proposals stay local to their owning node.
      2. Pinned `canonical_gitea_owner` (non-'auto') wins unconditionally for shared Heartwood.
      3. Otherwise rank all online nodes deterministically by:
         (local_gitea_online DESC, discord_owner_configured DESC, is_thread_ring_master DESC, node_id ASC)
    """
    c = cfg or load_proposal_config()
    self_node = swarm_protocol._local_node_id()
    tk = (target_kind or "heartwood").strip().lower()
    if tk == "ecotype":
        return {"authority_node": self_node, "is_self": True, "reason": "ecotype_local_owner"}

    pinned = str(c.get("canonical_gitea_owner") or "auto").strip()
    if pinned and pinned.lower() != "auto":
        canon = swarm_protocol.resolve_peer_canonical_id(pinned) if pinned.lower() != self_node.lower() else self_node
        return {
            "authority_node": canon,
            "is_self": canon.lower() == self_node.lower(),
            "reason": f"pinned_canonical_owner:{canon}",
        }

    # Determine ring master of the thread's ring (if known)
    thread_master = ""
    rings_info = swarm_protocol.list_rings()
    own_r = rings_info.get("own_ring") or {}
    own_rid = str(own_r.get("ring_id") or "").upper()
    rid_up = (thread_ring_id or "").strip().upper()
    if rid_up and rid_up == own_rid:
        thread_master = self_node
    else:
        for m in (rings_info.get("memberships") or []):
            if str(m.get("ring_id") or "").upper() == rid_up:
                thread_master = str(m.get("master_node") or "")
                break

    self_gitea = is_local_gitea_online() if local_gitea_online is None else bool(local_gitea_online)
    self_disc = _has_discord_owner_configured() if local_discord_owner is None else bool(local_discord_owner)

    candidates: list[dict[str, Any]] = [{
        "node_id": self_node,
        "gitea_online": self_gitea,
        "discord_owner": self_disc,
        "is_thread_master": bool(thread_master and thread_master.lower() == self_node.lower()),
    }]

    summary = peers_summary
    if summary is None:
        try:
            import swarm_daemon  # noqa: E402
            summary = swarm_daemon.summarize_peers_and_recommendations()
        except Exception:
            summary = {"peers": []}

    for p in (summary.get("peers") or []):
        nid = str(p.get("node_id") or "").strip()
        if not nid or nid.lower() == self_node.lower():
            continue
        if str(p.get("state") or "").lower() != "online":
            continue
        ct = p.get("compute_telemetry") if isinstance(p.get("compute_telemetry"), dict) else {}
        caps = p.get("capabilities") if isinstance(p.get("capabilities"), dict) else {}
        meta = p.get("meta") if isinstance(p.get("meta"), dict) else {}
        p_gitea = bool(ct.get("gitea_online") or caps.get("gitea_online") or meta.get("gitea_online"))
        p_disc = bool(ct.get("discord_owner") or caps.get("discord_owner") or meta.get("discord_owner"))
        candidates.append({
            "node_id": nid,
            "gitea_online": p_gitea,
            "discord_owner": p_disc,
            "is_thread_master": bool(thread_master and thread_master.lower() == nid.lower()),
        })

    candidates.sort(
        key=lambda x: (
            0 if x["gitea_online"] else 1,
            0 if x["discord_owner"] else 1,
            0 if x["is_thread_master"] else 1,
            x["node_id"].lower(),
        )
    )
    winner = candidates[0]
    return {
        "authority_node": winner["node_id"],
        "is_self": winner["node_id"].lower() == self_node.lower(),
        "reason": f"elected(gitea={winner['gitea_online']},discord={winner['discord_owner']},ring_master={winner['is_thread_master']})",
        "candidates": candidates,
    }


# ── Persistent Proposal Registry ─────────────────────────────────────────────

def _load_proposals_doc() -> dict[str, Any]:
    doc = swarm_protocol._read_json(_proposals_path(), {"proposals": {}, "by_fp": {}})
    if not isinstance(doc, dict):
        doc = {"proposals": {}, "by_fp": {}}
    doc.setdefault("proposals", {})
    doc.setdefault("by_fp", {})
    return doc


def _find_local_duplicate(doc: dict[str, Any], prop: dict[str, Any], cutoff: float = 0.70) -> dict[str, Any] | None:
    proposals = doc.get("proposals") or {}
    by_fp = doc.get("by_fp") or {}
    fp = prop["proposal_fp"]
    if fp in by_fp and by_fp[fp] in proposals:
        cand = proposals[by_fp[fp]]
        if cand.get("status") not in ("rejected", "closed"):
            return cand
    # Fuzzy Jaccard dedup on (files + title tokens) across active proposals
    p_sig = {f.lower() for f in (prop.get("files") or [])} | _title_tokens(prop.get("title", ""))
    for cand in proposals.values():
        if cand.get("status") in ("rejected", "closed"):
            continue
        if str(cand.get("target_kind") or "heartwood") != str(prop.get("target_kind") or "heartwood"):
            continue
        c_sig = {f.lower() for f in (cand.get("files") or [])} | _title_tokens(cand.get("title", ""))
        if _jaccard_similarity(p_sig, c_sig) >= cutoff:
            return cand
    return None


def _mint_accept_key(existing: dict[str, Any]) -> str:
    for _ in range(32):
        key = f"SP-{secrets.token_hex(3).upper()}"
        if key not in existing:
            return key
    return f"SP-{secrets.token_hex(3).upper()}"


def _check_fifo_backpressure() -> tuple[bool, str]:
    """Ensure autonomous Tier A remediation respects FIFO IPC priority & backpressure."""
    try:
        sys.path.insert(0, str(LODGE_DIR / "lib" / "ipc"))
        import lease_manager  # noqa: E402
        st_all = lease_manager.get_all_statuses()
        for ep in (st_all.get("endpoints") or []):
            status = str(ep.get("status") or "IDLE").upper()
            if status in ("BACKPRESSURE", "STANDBY", "DRAINING"):
                return True, f"ipc_{status.lower()}:{ep.get('endpoint_id')}"
            for l in (ep.get("active_leases") or []):
                if int(l.get("priority") or 0) >= 90:
                    return True, f"human_active:{ep.get('endpoint_id')}"
        return False, "ok"
    except Exception:
        return False, "lease_manager_unavailable"


# ── Main Harvest / Arbitration / Tier Gate Entrypoint ────────────────────────

def submit_proposal(
    prop: dict[str, Any],
    *,
    thread_id: str = "",
    ring_id: str = "",
    peers_summary: dict[str, Any] | None = None,
    publish_fn: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
    gitea_create_fn: Callable[[dict[str, Any]], tuple[bool, int | None, str]] | None = None,
    gitea_dup_fn: Callable[[str], dict[str, Any] | None] | None = None,
    gitea_comment_fn: Callable[[int, str], bool] | None = None,
    local_gitea_online: bool | None = None,
    local_discord_owner: bool | None = None,
    enqueue_fn: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    skip_authority_forward: bool = False,
) -> dict[str, Any]:
    """Arbitrate, deduplicate, create Gitea issue on canonical authority, and apply Tier B / Tier A policy."""
    cfg = load_proposal_config()
    if not cfg.get("enabled", True):
        return {"ok": True, "skipped": True, "reason": "proposals_disabled"}

    self_node = swarm_protocol._local_node_id()
    now_ts = int(time.time())
    auth = resolve_canonical_authority(
        target_kind=str(prop.get("target_kind") or "heartwood"),
        thread_ring_id=ring_id,
        peers_summary=peers_summary,
        cfg=cfg,
        local_gitea_online=local_gitea_online,
        local_discord_owner=local_discord_owner,
    )

    # Non-authority node forwards signed proposal_submit over mTLS MQTT instead of creating a duplicate local Gitea issue
    if not skip_authority_forward and not auth["is_self"]:
        target_auth = auth["authority_node"]
        fwd_payload = {
            "kind": "proposal_submit",
            "proposal": prop,
            "thread_id": thread_id,
            "ring_id": ring_id,
            "submitted_by": self_node,
            "hlc_ms": int(time.time() * 1000),
        }
        ok_pub = False
        try:
            import swarm_daemon  # noqa: E402
            rctx = swarm_daemon._resolve_ring_for_peer(target_auth, ring_id=ring_id)
            rid = str(ring_id or rctx.get("ring_id") or "").upper()
            cid = str(rctx.get("slug") or "blue-lodge")
            brk = str(rctx.get("broker_url") or "127.0.0.1:1883")
            base = f"bl/{rid}" if (rid and swarm_protocol.RING_ID_RE.match(rid)) else f"lodge/swarm/{cid}"
            pub = publish_fn or swarm_daemon.mqtt_publish_signed
            ok_pub, _ = pub(
                f"{base}/proposal/submit/{target_auth}",
                fwd_payload,
                cluster_id=cid,
                ring_id=rid,
                broker=brk,
                tls_mode=str(rctx.get("tls_mode") or ""),
                ca_file=str(rctx.get("ca_file") or ""),
                cert_file=str(rctx.get("cert_file") or ""),
                key_file=str(rctx.get("key_file") or ""),
            )
        except Exception:
            ok_pub = False
        return {
            "ok": ok_pub,
            "forwarded": True,
            "authority_node": target_auth,
            "authority_reason": auth["reason"],
            "proposal_fp": prop["proposal_fp"],
        }

    # Canonical authority path: check local registry + Gitea dedup under lock
    fp = prop["proposal_fp"]
    cutoff = float(cfg.get("jaccard_dedup_cutoff", 0.70))
    g_dup_fn = gitea_dup_fn or _gitea_find_duplicate_issue
    g_com_fn = gitea_comment_fn or _gitea_comment_issue
    g_crt_fn = gitea_create_fn or _gitea_create_proposal_issue

    def _claim_or_dedup() -> tuple[str, dict[str, Any]]:
        doc = _load_proposals_doc()
        dup = _find_local_duplicate(doc, prop, cutoff=cutoff)
        if dup is not None:
            key = dup["accept_key"]
            corrob = list(dup.get("corroborations") or [])
            proposer = str(prop.get("proposed_by") or self_node)
            if proposer not in corrob:
                corrob.append(proposer)
            dup["corroborations"] = corrob
            dup["updated_at"] = now_ts
            if prop.get("repro_verified") and not dup.get("repro_verified"):
                dup["repro_verified"] = True
                dup["repro_cmd"] = prop.get("repro_cmd") or dup.get("repro_cmd", "")
                dup["repro_summary"] = prop.get("repro_summary") or dup.get("repro_summary", "")
            doc["proposals"][key] = dup
            doc["by_fp"][fp] = key
            swarm_protocol._atomic_write_json(_proposals_path(), doc)
            return "dedup", dict(dup)

        # Also check Gitea directly in case proposals.json was pruned
        g_existing = g_dup_fn(fp) if (local_gitea_online if local_gitea_online is not None else is_local_gitea_online()) else None
        key = _mint_accept_key(doc["proposals"])
        rec = {
            "accept_key": key,
            "proposal_fp": fp,
            "title": prop["title"],
            "severity": prop.get("severity", "normal"),
            "target_kind": prop.get("target_kind", "heartwood"),
            "files": list(prop.get("files") or []),
            "denylisted_files": list(prop.get("denylisted_files") or []),
            "repro_verified": bool(prop.get("repro_verified")),
            "repro_cmd": prop.get("repro_cmd", ""),
            "repro_summary": prop.get("repro_summary", ""),
            "recommended_fix": prop.get("recommended_fix", ""),
            "proposed_by": str(prop.get("proposed_by") or self_node),
            "corroborations": [str(prop.get("proposed_by") or self_node)],
            "thread_id": thread_id,
            "ring_id": ring_id,
            "authority_node": self_node,
            "gitea_issue": int(g_existing["number"]) if isinstance(g_existing, dict) and g_existing.get("number") else None,
            "gitea_url": str(g_existing.get("html_url") or "") if isinstance(g_existing, dict) else "",
            "status": "pending_approval",
            "tier": "tier_b",
            "created_at": now_ts,
            "updated_at": now_ts,
        }
        doc["proposals"][key] = rec
        doc["by_fp"][fp] = key
        swarm_protocol._atomic_write_json(_proposals_path(), doc)
        return ("dedup_gitea" if g_existing else "new"), dict(rec)

    mode, rec = swarm_protocol._with_lock("swarm_proposals", _claim_or_dedup)
    if mode in ("dedup", "dedup_gitea"):
        if rec.get("gitea_issue"):
            g_com_fn(
                int(rec["gitea_issue"]),
                f"### Swarm Corroboration (`{prop.get('proposed_by') or self_node}` · thread `{thread_id}`)\n"
                f"- **Repro Verified:** `{'YES' if prop.get('repro_verified') else 'NO'}`\n"
                f"- **Summary:** {prop.get('repro_summary') or prop.get('recommended_fix') or 'Corroborated identical fingerprint.'}",
            )
        return {"ok": True, "deduplicated": True, "mode": mode, "proposal": rec}

    # New unique proposal: create Gitea issue (when online)
    gitea_ok = False
    if local_gitea_online if local_gitea_online is not None else is_local_gitea_online():
        gitea_ok, issue_num, issue_url = g_crt_fn(rec)
        if gitea_ok and issue_num:
            rec["gitea_issue"] = issue_num
            rec["gitea_url"] = issue_url

            def _save_gitea() -> None:
                doc = _load_proposals_doc()
                if rec["accept_key"] in doc["proposals"]:
                    doc["proposals"][rec["accept_key"]]["gitea_issue"] = issue_num
                    doc["proposals"][rec["accept_key"]]["gitea_url"] = issue_url
                    swarm_protocol._atomic_write_json(_proposals_path(), doc)

            swarm_protocol._with_lock("swarm_proposals", _save_gitea)

    # Evaluate Tier A Autonomous Remediation vs Tier B Operator Confirmation
    tier_a_eligible = False
    tier_a_block_reason = "tier_a_disabled"
    if cfg.get("auto_remediate_tier_a", False):
        if cfg.get("tier_a_require_repro", True) and not rec.get("repro_verified"):
            tier_a_block_reason = "repro_not_verified"
        elif rec.get("denylisted_files"):
            tier_a_block_reason = f"denylisted_files:{','.join(rec['denylisted_files'])}"
        elif _tier_a_runs_today(now_ts) >= int(cfg.get("tier_a_max_per_day", 2)):
            tier_a_block_reason = f"tier_a_daily_cap:{cfg.get('tier_a_max_per_day', 2)}"
        else:
            bp, bp_reason = _check_fifo_backpressure()
            if bp:
                tier_a_block_reason = f"fifo_backpressure:{bp_reason}"
            else:
                tier_a_eligible = True
                tier_a_block_reason = ""

    if tier_a_eligible:
        acc = accept_proposal(
            rec["accept_key"],
            worker_backend=str(cfg.get("default_worker_backend") or "lodge"),
            approved_by="tier_a_auto",
            enqueue_fn=enqueue_fn,
            gitea_comment_fn=g_com_fn,
            discord_poster=discord_poster,
        )
        return {
            "ok": True,
            "deduplicated": False,
            "tier": "tier_a_auto",
            "proposal": acc.get("proposal", rec),
            "remediation": acc,
        }

    # Tier B: send structured Owner Discord DM confirmation with SP-XXXXXX accept key + record in escalations.db
    dm_sent, dm_err = _notify_tier_b_proposal(rec, tier_a_block_reason=tier_a_block_reason, discord_poster=discord_poster)
    return {
        "ok": True,
        "deduplicated": False,
        "tier": "tier_b",
        "tier_a_block_reason": tier_a_block_reason,
        "discord_sent": dm_sent,
        "discord_error": dm_err,
        "proposal": rec,
    }


def _notify_tier_b_proposal(
    rec: dict[str, Any],
    *,
    tier_a_block_reason: str = "",
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
) -> tuple[bool, str]:
    key = rec["accept_key"]
    issue_str = f"#{rec['gitea_issue']}" if rec.get("gitea_issue") else "local-only"
    files_s = ", ".join(f"`{f}`" for f in (rec.get("files") or [])[:5]) or "_unspecified_"
    repro_badge = "VERIFIED" if rec.get("repro_verified") else "UNVERIFIED"
    dm_txt = (
        f"**[Swarm Proposal · Tier B Confirmation · `{key}`]**\n"
        f"- **Title:** {rec['title']}\n"
        f"- **Gitea Issue:** `{issue_str}` · **Severity:** `{rec.get('severity', 'normal')}` · **Repro:** `{repro_badge}`\n"
        f"- **Files:** {files_s}\n"
        f"- **Proposed By:** `{rec.get('proposed_by', '?')}` (thread `{rec.get('thread_id', '-')}`)\n"
        + (f"- **Evidence:** {str(rec.get('repro_summary') or '')[:260]}\n" if rec.get("repro_summary") else "")
        + f"\nReply:\n"
        f"• `accept {key}` — start local Lodge remediation\n"
        f"• `accept {key} agy [model]` — start Antigravity CLI remediation (default: `{DEFAULT_AGY_MODEL}`)\n"
        f"• `reject {key} [reason]` — reject & close Gitea issue"
    )
    # Record in escalations.db inbox if available (non-fatal)
    try:
        sys.path.insert(0, str(LODGE_DIR / "lib" / "comms"))
        import escalation  # noqa: E402
        con = escalation.connect()
        try:
            now_ts = int(time.time())
            con.execute(
                "INSERT OR REPLACE INTO escalations(id, ts, kind, subject, severity, text, plan_id, context, source, status, reason, channel, delivered_at, message) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"esc_{key.lower()}",
                    now_ts,
                    "swarm/proposal",
                    rec["proposal_fp"],
                    "normal" if rec.get("severity") != "high" else "urgent",
                    dm_txt,
                    key,
                    json.dumps({"accept_key": key, "gitea_issue": rec.get("gitea_issue"), "tier_a_block": tier_a_block_reason}),
                    "swarm_proposals",
                    "sent",
                    "tier_b_proposal",
                    "discord_dm",
                    now_ts,
                    dm_txt,
                ),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        pass

    if discord_poster is not None:
        return discord_poster(dm_txt)
    try:
        import swarm_curiosity  # noqa: E402
        return swarm_curiosity.send_owner_curiosity_dm(dm_txt)
    except Exception as exc:
        return False, str(exc)[:160]


def harvest_thread_proposals(
    *,
    thread_id: str,
    turns: list[dict[str, Any]],
    thread_meta: dict[str, Any] | None = None,
    anchors: list[str] | None = None,
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Extract and arbitrate any `[SWARM_PROPOSAL]` blocks from a closed grounded thread."""
    extracted = extract_proposals_from_turns(turns)
    if not extracted:
        return {"ok": True, "count": 0, "proposals": []}
    meta = thread_meta or {}
    ring_id = str(meta.get("ring_id") or "")
    results: list[dict[str, Any]] = []
    for prop in extracted[:3]:
        res = submit_proposal(
            prop,
            thread_id=thread_id,
            ring_id=ring_id,
            discord_poster=discord_poster,
        )
        if res.get("proposal"):
            results.append(res["proposal"])
        elif res.get("forwarded"):
            results.append({"proposal_fp": prop["proposal_fp"], "forwarded_to": res.get("authority_node")})
    return {"ok": True, "count": len(results), "proposals": results}


# ── Operator Accept / Reject & Remediation Enqueue ───────────────────────────

def _default_enqueue_remediation(rec: dict[str, Any], worker_backend: str, agy_model: str = "") -> dict[str, Any]:
    """Write proposal issue markdown, enqueue via remediation_queue_add(), and kick off remediation_run()."""
    gdir = swarm_protocol._george_dir()
    issues_dir = gdir / "issues"
    issues_dir.mkdir(parents=True, exist_ok=True)
    key = rec["accept_key"]
    issue_num = rec.get("gitea_issue")
    isf = issues_dir / f"issue_swarm_{key.lower()}.md"
    files_md = "\n".join(f"- `{f}`" for f in (rec.get("files") or [])) or "- _(see description)_"
    eff_model = normalize_agy_model(agy_model, fallback=DEFAULT_AGY_MODEL) if worker_backend in ("agy", "auto") else ""
    body = (
        f"# {rec['title']} [fingerprint:swarm_{rec['proposal_fp']}]\n\n"
        f"**Source:** Sovereign Swarm Proposal (`{key}`)\n"
        + (f"**Gitea Issue:** #{issue_num}\n" if issue_num else "")
        + f"**Worker Backend:** {worker_backend}\n"
        + (f"**AGY Model:** {eff_model}\n" if eff_model else "")
        + f"**Severity:** {rec.get('severity', 'normal')}\n"
        f"**Empirical Repro Verified:** {'YES' if rec.get('repro_verified') else 'NO'}\n\n"
        f"## Cited Files\n{files_md}\n\n"
        f"## Empirical Verification\n"
        f"- Command: `{rec.get('repro_cmd') or 'none'}`\n"
        f"- Summary: {rec.get('repro_summary') or 'None'}\n\n"
        f"## Recommended Fix\n{rec.get('recommended_fix') or 'See linked thread.'}\n"
    )
    isf.write_text(body, encoding="utf-8")

    env = dict(os.environ)
    env["LODGE_DIR"] = str(LODGE_DIR)
    env["GEORGE_DIR"] = str(gdir)
    env["REMEDIATION_WORKER_BACKEND"] = worker_backend
    if eff_model:
        env["REMEDIATION_AGY_MODEL"] = eff_model
    env["REMEDIATION_PROPOSAL_KEY"] = key
    prio = "high" if rec.get("severity") == "high" else "normal"
    cmd = (
        'source "$LODGE_DIR/lib/core/ui.sh" 2>/dev/null || true; '
        'source "$LODGE_DIR/lib/agents/remediation.sh" && '
        'tid=$(remediation_queue_add "$1" "" "$2" "$3") && '
        'printf "%s\\n" "$tid"'
    )
    r = subprocess.run(
        ["bash", "-c", cmd, "_", str(isf), prio, f"[Swarm {key}] {rec['title']}"],
        env=env, capture_output=True, text=True, check=False, timeout=20,
    )
    tid = (r.stdout or "").strip().splitlines()[-1].strip() if (r.stdout or "").strip() else ""
    if r.returncode != 0 or not tid:
        return {"ok": False, "error": (r.stderr or "remediation_queue_add_failed")[:240]}

    # Stamp Gitea labels so remediation_gitea_intake won't double-enqueue it
    if issue_num:
        _gitea_add_labels(int(issue_num), ["remediate", "george-queued"])

    # Launch remediation_run asynchronously in its own session (respects Slot 1 lock + FIFO IPC)
    if os.environ.get("_LODGE_TESTING") != "1" and os.environ.get("LODGE_TEST_MODE") != "1":
        launch_cmd = (
            'source "$LODGE_DIR/lib/core/ui.sh" 2>/dev/null || true; '
            'source "$LODGE_DIR/lib/agents/remediation.sh" && '
            'remediation_run "$1"'
        )
        subprocess.Popen(
            ["bash", "-c", launch_cmd, "_", tid],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    return {"ok": True, "task_id": tid, "issue_file": str(isf), "worker_backend": worker_backend}


def accept_proposal(
    accept_key: str,
    *,
    worker_backend: str = "",
    agy_model: str = "",
    approved_by: str = "operator",
    enqueue_fn: Callable[..., dict[str, Any]] | None = None,
    gitea_comment_fn: Callable[[int, str], bool] | None = None,
    discord_poster: Callable[[str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Approve a pending SP-XXXXXX proposal, resolve worker backend with AGY guardrails, and start remediation."""
    key = (accept_key or "").strip().upper()
    if not PROPOSAL_KEY_RE.fullmatch(key):
        return {"ok": False, "error": f"invalid_proposal_key:{key}"}

    cfg = load_proposal_config()
    req_backend = (worker_backend or cfg.get("default_worker_backend") or "lodge").strip().lower()
    if req_backend not in VALID_WORKER_BACKENDS:
        return {"ok": False, "error": f"invalid_worker_backend:{req_backend}"}

    # Enforce AGY guardrails cleanly
    eff_backend = req_backend
    eff_agy_model = ""
    agy_fallback_reason = ""
    if req_backend in ("agy", "auto"):
        agy_ok, agy_reason, agy_info = check_agy_guardrails(cfg=cfg)
        if agy_ok:
            eff_backend = "agy"
            eff_agy_model = normalize_agy_model(
                agy_model,
                fallback=normalize_agy_model(cfg.get("agy_model"), fallback=DEFAULT_AGY_MODEL),
            )
        elif req_backend == "agy":
            return {"ok": False, "error": f"agy_guardrail_blocked:{agy_reason}", "agy_guardrails": agy_info}
        else:
            eff_backend = "lodge"
            agy_fallback_reason = agy_reason

    doc = _load_proposals_doc()
    rec = (doc.get("proposals") or {}).get(key)
    if not rec:
        return {"ok": False, "error": f"proposal_not_found:{key}"}
    if rec.get("status") in ("remediating", "completed"):
        return {"ok": False, "error": f"proposal_already_{rec.get('status')}", "proposal": rec}

    if enqueue_fn is not None:
        try:
            enq_res = enqueue_fn(rec, eff_backend, eff_agy_model)
        except TypeError:
            enq_res = enqueue_fn(rec, eff_backend)
    else:
        enq_res = _default_enqueue_remediation(rec, eff_backend, eff_agy_model)
    if not enq_res.get("ok"):
        return {"ok": False, "error": enq_res.get("error", "enqueue_failed"), "proposal": rec}

    now_ts = int(time.time())
    task_id = str(enq_res.get("task_id") or "")
    if eff_backend == "agy":
        record_agy_usage(task_id=task_id, proposal_key=key)

    def _mark_accepted() -> dict[str, Any]:
        d = _load_proposals_doc()
        p = (d.get("proposals") or {}).get(key)
        if p is not None:
            p["status"] = "remediating"
            p["tier"] = "tier_a_auto" if approved_by == "tier_a_auto" else "tier_b_approved"
            p["approved_by"] = approved_by
            p["approved_at"] = now_ts
            p["updated_at"] = now_ts
            p["worker_backend"] = eff_backend
            if eff_agy_model:
                p["agy_model"] = eff_agy_model
            p["remediation_task_id"] = task_id
            if agy_fallback_reason:
                p["agy_fallback_reason"] = agy_fallback_reason
            swarm_protocol._atomic_write_json(_proposals_path(), d)
            return dict(p)
        return dict(rec)

    updated = swarm_protocol._with_lock("swarm_proposals", _mark_accepted)
    if updated.get("gitea_issue"):
        g_com = gitea_comment_fn or _gitea_comment_issue
        g_com(
            int(updated["gitea_issue"]),
            f"### Proposal Accepted (`{key}` · `{approved_by}`)\n"
            f"- **Remediation Task:** `{task_id}`\n"
            f"- **Worker Backend:** `{eff_backend}`"
            + (f" (`{eff_agy_model}`)" if eff_agy_model else "")
            + (f" _(auto fallback from AGY: `{agy_fallback_reason}`)_" if agy_fallback_reason else ""),
        )
    if approved_by == "tier_a_auto" and discord_poster is not None:
        discord_poster(
            f"**[Swarm Proposal · Tier A Auto-Remediating · `{key}`]**\n"
            f"- **Title:** {updated['title']}\n"
            f"- **Task:** `{task_id}` · **Worker:** `{eff_backend}`"
            + (f" (`{eff_agy_model}`)" if eff_agy_model else "")
            + f" · **Gitea:** `#{updated.get('gitea_issue') or '-'}`"
        )
    return {
        "ok": True,
        "accept_key": key,
        "task_id": task_id,
        "worker_backend": eff_backend,
        "agy_model": eff_agy_model,
        "agy_fallback_reason": agy_fallback_reason,
        "proposal": updated,
    }


def reject_proposal(
    accept_key: str,
    *,
    reason: str = "",
    rejected_by: str = "operator",
    gitea_close_fn: Callable[[int, str], bool] | None = None,
) -> dict[str, Any]:
    key = (accept_key or "").strip().upper()
    if not PROPOSAL_KEY_RE.fullmatch(key):
        return {"ok": False, "error": f"invalid_proposal_key:{key}"}

    now_ts = int(time.time())
    clean_reason = (reason or "Rejected by operator").strip()[:400]

    def _mark_rejected() -> dict[str, Any] | None:
        d = _load_proposals_doc()
        p = (d.get("proposals") or {}).get(key)
        if not p:
            return None
        p["status"] = "rejected"
        p["rejected_by"] = rejected_by
        p["rejected_at"] = now_ts
        p["reject_reason"] = clean_reason
        p["updated_at"] = now_ts
        swarm_protocol._atomic_write_json(_proposals_path(), d)
        return dict(p)

    updated = swarm_protocol._with_lock("swarm_proposals", _mark_rejected)
    if not updated:
        return {"ok": False, "error": f"proposal_not_found:{key}"}
    if updated.get("gitea_issue"):
        close_fn = gitea_close_fn or _gitea_close_issue
        close_fn(int(updated["gitea_issue"]), f"Proposal `{key}` rejected by `{rejected_by}`: {clean_reason}")
    return {"ok": True, "accept_key": key, "proposal": updated}


def update_proposal_remediation_outcome(accept_key: str, *, status: str, pr_url: str = "", detail: str = "") -> bool:
    """Called by remediation.sh when a proposal remediation loop finishes."""
    key = (accept_key or "").strip().upper()
    if not PROPOSAL_KEY_RE.fullmatch(key):
        return False
    now_ts = int(time.time())

    def _op() -> bool:
        d = _load_proposals_doc()
        p = (d.get("proposals") or {}).get(key)
        if not p:
            return False
        p["status"] = status
        p["updated_at"] = now_ts
        if pr_url:
            p["pr_url"] = pr_url
        if detail:
            p["outcome_detail"] = detail[:400]
        swarm_protocol._atomic_write_json(_proposals_path(), d)
        return True

    return swarm_protocol._with_lock("swarm_proposals", _op)


def list_proposals(*, status_filter: str = "all", limit: int = 30) -> dict[str, Any]:
    doc = _load_proposals_doc()
    cfg = load_proposal_config()
    items = list((doc.get("proposals") or {}).values())
    if status_filter and status_filter != "all":
        items = [x for x in items if str(x.get("status") or "") == status_filter]
    items.sort(key=lambda x: int(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
    agy_ok, agy_reason, agy_info = check_agy_guardrails(cfg=cfg)
    auth = resolve_canonical_authority(cfg=cfg)
    return {
        "ok": True,
        "count": len(items),
        "proposals": items[: max(1, min(limit, 100))],
        "config": cfg,
        "agy_ready": agy_ok,
        "agy_status_reason": agy_reason,
        "agy_guardrails": agy_info,
        "known_agy_models": list(KNOWN_AGY_MODELS),
        "canonical_authority": auth["authority_node"],
        "canonical_is_self": auth["is_self"],
        "tier_a_runs_24h": _tier_a_runs_today(),
    }


def get_proposal(accept_key: str) -> dict[str, Any]:
    key = (accept_key or "").strip().upper()
    if not PROPOSAL_KEY_RE.fullmatch(key):
        return {"ok": False, "error": f"invalid_proposal_key:{key}"}
    doc = _load_proposals_doc()
    rec = (doc.get("proposals") or {}).get(key)
    if not rec:
        return {"ok": False, "error": f"proposal_not_found:{key}"}
    return {"ok": True, "proposal": rec}
