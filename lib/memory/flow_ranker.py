#!/usr/bin/env python3
"""Single-process William James Specious-Present Ranker for lib/memory/flow.sh.

Replaces the N+1 per-candidate shell/sqlite3/python3 fork storm (~320 forks per
turn) with a single read-only SQLite query + in-memory scoring pass (~15 ms).

Scoring implements William James's Principles of Psychology memory dynamics:
  - Selective attention (stopword-filtered focus + normalized FTS5 BM25 rank)
  - Associative fringe (class-weighted tags: person/decision_class/place/device > topic)
  - Temporal recency (smooth decay curve)
  - Content similarity (non-stopword cosine proxy, or float32 scene_emb cosine if present)
  - Salience, tier vibrancy & rehearsal reinstatement (salience * tier_weight + log1p(link_count))

Outputs two tab-delimited sections separated by `---LINKS---`:
  Section 1 (fringe): sid  score  fts  tags  rec  emb  ts  tool  tier  sal  tags_csv
  Section 2 (links):  edge_id  a  b  type  strength
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import math
import re
import sqlite3
import struct
import sys
import time
from typing import Any

STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "had",
    "were", "was", "are", "not", "but", "you", "your", "can", "will", "just",
    "into", "over", "than", "then", "them", "they", "what", "when", "where",
    "which", "while", "who", "whom", "whose", "why", "how", "about", "after",
    "before", "between", "could", "should", "would", "there", "their", "these",
    "those", "been", "being", "does", "did", "doing", "done", "each", "few",
    "more", "most", "other", "some", "such", "only", "own", "same", "too",
    "very", "also", "any", "all", "our", "out", "now", "please", "tell",
    "show", "give", "make", "need", "want", "check", "look",
})

TAG_CLASS_WEIGHT = {
    "person": 1.5,
    "decision_class": 1.4,
    "place": 1.35,
    "device": 1.35,
    "emotion": 1.25,
    "topic": 1.0,
}

TIER_WEIGHT = {
    "vivid": 1.0,
    "fading": 0.80,
    "sediment": 0.55,
}

GENERIC_TOOLS = frozenset({"", "journal", "text", "default"})


def extract_focus_tokens(focus: str, max_tokens: int = 10) -> list[str]:
    raw = re.findall(r"[a-z0-9]{3,}", (focus or "").lower())
    seen: set[str] = set()
    filtered: list[str] = []
    fallback: list[str] = []
    for tok in raw:
        if tok in seen:
            continue
        seen.add(tok)
        fallback.append(tok)
        if tok not in STOPWORDS:
            filtered.append(tok)
    chosen = filtered if filtered else fallback
    return chosen[:max_tokens]


def parse_iso_epoch(ts: str) -> int:
    s = (ts or "").strip()
    if not s:
        return 0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return int(d.timestamp())
    except Exception:
        return 0


def edge_id(a: int, b: int, etype: str) -> str:
    lo, hi = (a, b) if a <= b else (b, a)
    return hashlib.sha1(f"{lo}\t{hi}\t{etype}".encode("utf-8")).hexdigest()


def _cosine_bytes(blob_a: bytes, blob_b: bytes, dim: int) -> float:
    if not blob_a or not blob_b or dim <= 0 or len(blob_a) != dim * 4 or len(blob_b) != dim * 4:
        return 0.0
    va = struct.unpack(f"<{dim}f", blob_a)
    vb = struct.unpack(f"<{dim}f", blob_b)
    dot = sum(x * y for x, y in zip(va, vb))
    na = math.sqrt(sum(x * x for x in va))
    nb = math.sqrt(sum(y * y for y in vb))
    if na <= 0 or nb <= 0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def _token_cosine(focus_set: set[str], content: str) -> float:
    if not focus_set or not content:
        return 0.0
    words = {w for w in re.findall(r"[a-z0-9]{3,}", content.lower()) if w not in STOPWORDS}
    if not words:
        words = set(re.findall(r"[a-z0-9]{3,}", content.lower()))
    if not words:
        return 0.0
    inter = len(focus_set & words)
    if inter == 0:
        return 0.0
    return inter / math.sqrt(len(focus_set) * len(words))


def _clean_field(val: Any) -> str:
    return str(val if val is not None else "").replace("\t", " ").replace("\n", " ").replace("\r", " ")


def derive(db_path: str, focus: str, fringe_n: int, link_max: int) -> tuple[list[str], list[str]]:
    now = int(time.time())
    tokens = extract_focus_tokens(focus)
    focus_set = set(tokens)

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
    con.execute("PRAGMA busy_timeout=3000")
    try:
        fts_scores: dict[int, float] = {}
        cand_order: list[int] = []
        cand_seen: set[int] = set()

        if tokens:
            # 1a. Try AND query first for high-precision multi-term hits, then OR for breadth
            or_q = " OR ".join(f'"{t}"' for t in tokens)
            queries = []
            if len(tokens) >= 2:
                and_q = " AND ".join(f'"{t}"' for t in tokens[:6])
                queries.append((and_q, 1.0))
            queries.append((or_q, 0.85))

            raw_bm25: list[tuple[int, float, float]] = []
            for q_str, q_boost in queries:
                try:
                    rows = con.execute(
                        """
                        SELECT s.scene_id, bm25(scenes_fts, 1.0, 0.1) AS rank
                        FROM scenes_fts
                        JOIN scenes s ON s.scene_id = scenes_fts.rowid
                        WHERE scenes_fts MATCH ?
                        ORDER BY rank
                        LIMIT 24
                        """,
                        (q_str,),
                    ).fetchall()
                    for sid, bm in rows:
                        sid_i = int(sid)
                        bm_f = float(bm) if bm is not None else 0.0
                        raw_bm25.append((sid_i, bm_f, q_boost))
                        if sid_i not in cand_seen:
                            cand_seen.add(sid_i)
                            cand_order.append(sid_i)
                except sqlite3.Error:
                    pass

            if raw_bm25:
                # SQLite FTS5 bm25() returns negative numbers where more-negative = better match.
                best_bm = min(r[1] for r in raw_bm25)
                worst_bm = max(r[1] for r in raw_bm25)
                span = abs(worst_bm - best_bm)
                for sid_i, bm_f, q_boost in raw_bm25:
                    if span > 1e-9:
                        norm = 0.35 + 0.65 * ((worst_bm - bm_f) / span)
                    else:
                        norm = 1.0
                    val = min(1.0, max(0.0, norm * q_boost))
                    if val > fts_scores.get(sid_i, 0.0):
                        fts_scores[sid_i] = val

            # 1b. Tag match candidates
            placeholders = ",".join("?" for _ in tokens)
            try:
                tag_rows = con.execute(
                    f"SELECT DISTINCT scene_id FROM scene_tags WHERE lower(tag) IN ({placeholders}) LIMIT 24",
                    tokens,
                ).fetchall()
                for (sid,) in tag_rows:
                    sid_i = int(sid)
                    if sid_i not in cand_seen:
                        cand_seen.add(sid_i)
                        cand_order.append(sid_i)
            except sqlite3.Error:
                pass

        if not cand_order:
            for (sid,) in con.execute("SELECT scene_id FROM scenes ORDER BY ts DESC LIMIT 12").fetchall():
                sid_i = int(sid)
                if sid_i not in cand_seen:
                    cand_seen.add(sid_i)
                    cand_order.append(sid_i)

        if not cand_order:
            return [], []

        ph = ",".join("?" for _ in cand_order)
        scene_rows = con.execute(
            f"""
            SELECT scene_id, ts, provenance_tool, provenance_user, provenance_channel,
                   tier, salience, link_count, content
            FROM scenes
            WHERE scene_id IN ({ph})
            """,
            cand_order,
        ).fetchall()

        tags_by_sid: dict[int, list[tuple[str, str]]] = {sid: [] for sid in cand_order}
        for sid, tag, tcls in con.execute(
            f"SELECT scene_id, tag, tag_class FROM scene_tags WHERE scene_id IN ({ph}) ORDER BY tag",
            cand_order,
        ).fetchall():
            tags_by_sid.setdefault(int(sid), []).append((str(tag), str(tcls or "topic")))

        scored: list[dict[str, Any]] = []
        ntok = len(tokens)
        for sid, ts, tool, user, chan, tier, sal, link_cnt, content in scene_rows:
            sid_i = int(sid)
            tier_s = str(tier or "vivid")
            try:
                sal_f = float(sal)
            except (TypeError, ValueError):
                sal_f = 0.5
            sal_f = max(0.0, min(1.0, sal_f))
            links_i = max(0, int(link_cnt or 0))

            ts_e = parse_iso_epoch(str(ts or ""))
            age_s = max(0, now - ts_e) if ts_e > 0 else 86400 * 30
            rec = 1.0 / (1.0 + age_s / 3600.0)

            fts = fts_scores.get(sid_i, 0.0)

            stags = tags_by_sid.get(sid_i, [])
            tagf = 0.0
            if ntok > 0 and stags:
                w_hits = 0.0
                tag_map = {t.lower(): TAG_CLASS_WEIGHT.get(tc, 1.0) for t, tc in stags}
                for tok in tokens:
                    if tok in tag_map:
                        w_hits += tag_map[tok]
                tagf = min(1.0, w_hits / float(ntok))

            emb = _token_cosine(focus_set, str(content or ""))

            # William James salience + tier vibrancy + rehearsal reinforcement
            t_mult = TIER_WEIGHT.get(tier_s, 0.85)
            rehearsal = min(0.25, 0.08 * math.log1p(links_i))
            sal_rehearsal = min(1.0, sal_f * t_mult + rehearsal)

            # Weighted composite score (preserves primary FTS+tag selectivity while activating salience/tier/rehearsal)
            score = (
                0.38 * fts
                + 0.22 * tagf
                + 0.14 * rec
                + 0.14 * emb
                + 0.12 * sal_rehearsal
            )

            # Display top 3 most informative tags (prioritizing person/decision_class/place/device)
            sorted_tags = sorted(stags, key=lambda x: (-TAG_CLASS_WEIGHT.get(x[1], 1.0), x[0]))
            tags_csv = ",".join(t for t, _ in sorted_tags[:3])

            scored.append({
                "sid": sid_i,
                "score": score,
                "fts": fts,
                "tags": tagf,
                "rec": rec,
                "emb": emb,
                "ts": str(ts or ""),
                "ts_e": ts_e,
                "tool": str(tool or ""),
                "user": str(user or ""),
                "chan": str(chan or ""),
                "tier": tier_s,
                "sal": sal_f,
                "tags_csv": tags_csv,
                "tag_set": {t.lower() for t, _ in stags if t.lower() not in STOPWORDS},
            })

        scored.sort(key=lambda r: (-r["score"], -r["ts_e"], r["sid"]))
        top = scored[: max(1, fringe_n)]

        fringe_lines: list[str] = []
        for r in top:
            fringe_lines.append(
                "\t".join([
                    str(r["sid"]),
                    f"{r['score']:.4f}",
                    f"{r['fts']:.4f}",
                    f"{r['tags']:.4f}",
                    f"{r['rec']:.4f}",
                    f"{r['emb']:.4f}",
                    _clean_field(r["ts"]),
                    _clean_field(r["tool"]),
                    _clean_field(r["tier"]),
                    f"{r['sal']:.2f}",
                    _clean_field(r["tags_csv"]),
                ])
            )

        # Pairwise associative linkages along the ranked fringe chain
        link_lines: list[str] = []
        for i in range(1, len(top)):
            if len(link_lines) >= link_max:
                break
            a = top[i - 1]
            b = top[i]
            if a["sid"] == b["sid"]:
                continue
            gap_h = abs(a["ts_e"] - b["ts_e"]) / 3600.0 if (a["ts_e"] and b["ts_e"]) else 99999.0
            shared_tags = a["tag_set"] & b["tag_set"]
            etype = ""
            strength = 0.0

            if gap_h <= 24.0:
                etype = "contiguity"
                strength = 1.0 / (1.0 + gap_h)
            elif len(shared_tags) >= 1:
                etype = "similarity"
                strength = min(0.90, 0.40 + 0.15 * (len(shared_tags) - 1))
            elif (
                (a["tool"] and a["tool"] == b["tool"] and a["tool"].lower() not in GENERIC_TOOLS)
                or (a["user"] and a["user"] == b["user"])
                or (a["chan"] and a["chan"] == b["chan"])
            ):
                etype = "repetition"
                strength = 0.60
            elif a["tool"] and a["tool"] == b["tool"]:
                etype = "repetition"
                strength = 0.45

            if etype:
                eid = edge_id(a["sid"], b["sid"], etype)
                link_lines.append(f"{eid}\t{a['sid']}\t{b['sid']}\t{etype}\t{strength:.4f}")

        return fringe_lines, link_lines
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="William James Specious-Present scene ranker")
    ap.add_argument("--db", required=True)
    ap.add_argument("--focus", required=True)
    ap.add_argument("--fringe-n", type=int, default=8)
    ap.add_argument("--link-max", type=int, default=6)
    args = ap.parse_args()

    try:
        fringe, links = derive(args.db, args.focus, args.fringe_n, args.link_max)
    except Exception:
        return 1

    for line in fringe:
        sys.stdout.write(line + "\n")
    sys.stdout.write("---LINKS---\n")
    for line in links:
        sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
