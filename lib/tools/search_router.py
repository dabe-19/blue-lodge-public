"""Unified search router for Blue Lodge (refinement P4).

One entry point for every web search George makes (web.sh web_search, research_sandbox,
osint_watcher, finance_*, reverse_image_search):

    cache -> SearXNG (keyless, local) -> Brave (BRAVE_SEARCH_API_KEY) -> Serper -> DuckDuckGo lite

* Cache: file LRU under $GEORGE_DIR/cache/search (TTL 24h default, 6h news, 7d science).
* SearXNG quality floor: >= SEARCH_MIN_RESULTS results from >= SEARCH_MIN_ENGINES engines,
  otherwise the next provider is tried and results are merged (SearXNG first).
* SearXNG `unresponsive_engines` are reported as DEGRADED (in the result, in
  $GEORGE_DIR/state/search_health.json, and as a throttled `search.engine_degraded` event).
* Serper is paid (finite credits): only for caller=operator, never from cron, budget-capped.
* Brave has a daily budget (free tier ~2000/month).
* Temporal rewrite: "today/breaking" -> time_range=day, "this week/latest" -> week, ...

Network endpoints are overridable via env for tests (SEARXNG_URL, BRAVE_API_BASE,
SERPER_API_BASE, DDG_LITE_URL). Stdlib only.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

UA = "BlueLodge-Search-Router/1.0"
TTL_DEFAULT = 24 * 3600
TTL_NEWS = 6 * 3600
TTL_SCIENCE = 7 * 24 * 3600
VALID_CATEGORIES = {"general", "news", "science", "it", "images"}
VALID_TIME_RANGES = {"day", "week", "month", "year"}
VALID_CALLERS = {"operator", "agent", "cron", "discord", "eval", "test", "swarm"}

# Keyless general engines (live-verified 2026-11-28, broad pool excluding Bing & PoW-captcha engines).
# - `bing` / `bing news` excluded: Bing bot-defense serves decoy/adult SERPs and parser errors.
# - `startpage`, `mojeek`, `yahoo news` are upstream-inactive in SearXNG (PoW captcha / retired);
#   `marginalia` requires an API key; `zapmeta`, `qwant`, `google cse` return access denied.
# - Active broad keyless pool: brave, duckduckgo, yahoo, mwmbl, yandex, seznam, boardreader,
#   encyclosearch, wiby, wikipedia (10 engines, zero Bing).
SEARXNG_GENERAL_ENGINES = "brave,duckduckgo,yahoo,mwmbl,yandex,seznam,boardreader,encyclosearch,wiby,wikipedia"
SEARXNG_NEWS_ENGINES = "duckduckgo news,brave.news,wikinews,google news"

UNWANTED_DOMAINS = ("pinterest.", "facebook.com", "instagram.com", "tiktok.com",
                    "aliexpress.com", "temu.com", "pornhub.", "xhamster.", "xvideos.",
                    "xnxx.", "redtube.", "youporn.", "spankbang.", "footpornx.",
                    "ponx.video", "onlyfans.com", "chaturbate.", "stripchat.",
                    "brazzers.", "rule34.", "literotica.", "bdsmlr.", "clips4sale.")

ADULT_CONTENT_RE = re.compile(
    r"\b(porn|porno|xxx|fetish|onlyfans|nsfw|erotic|ponx|footjob|footpornx|"
    r"xhamster|pornhub|xvideos|xnxx|redtube|youporn|spankbang|chaturbate|"
    r"stripchat|brazzers|hentai|rule34|camgirl|sex\s+videos?|amateur\s+xxx)\b",
    re.I,
)


# ── paths / config ────────────────────────────────────────────────────
def _lodge_dir() -> Path:
    return Path(os.environ.get("LODGE_DIR") or Path(__file__).resolve().parents[2])


def _george_dir() -> Path:
    return Path(os.environ.get("GEORGE_DIR") or (_lodge_dir() / ".george"))


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _get_key(name: str) -> str:
    """Env first, then $GEORGE_DIR/keys.conf (KEY=value lines, same as api_get_key)."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    conf = _george_dir() / "keys.conf"
    try:
        for line in conf.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _pace_provider(provider: str, min_interval_s: float) -> None:
    """Serialize burst requests across parallel fifo_async subshells using a file lock."""
    if min_interval_s <= 0 or os.environ.get("SEARCH_NO_PACE") == "1":
        return
    state_dir = _george_dir() / "state"
    lock_path = state_dir / "search_pace.lock"
    stamp_path = state_dir / "search_pace.json"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                st = json.loads(stamp_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                st = {}
            now = time.time()
            last = float(st.get(provider, 0.0))
            wait_s = (last + min_interval_s) - now
            if 0 < wait_s <= 5.0:
                time.sleep(wait_s)
                now = time.time()
            st[provider] = now
            tmp = stamp_path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(st), encoding="utf-8")
            tmp.replace(stamp_path)
    except OSError:
        pass


def _retry_delay_from_exc(exc: urllib.error.HTTPError, attempt: int) -> float:
    hdr = exc.headers.get("Retry-After") if exc.headers else None
    if hdr:
        try:
            return min(8.0, max(0.3, float(hdr)))
        except ValueError:
            pass
    return min(4.0, 0.8 * (2 ** attempt))


def _http_json(url: str, headers: dict[str, str] | None = None, data: bytes | None = None,
               timeout: float = 8.0) -> Any:
    max_retries = _int_env("SEARCH_HTTP_RETRIES", 2)
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Accept": "application/json",
                                                              **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - fixed schemes below
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < max_retries:
                time.sleep(_retry_delay_from_exc(exc, attempt))
                continue
            raise


def _http_text(url: str, timeout: float = 10.0, max_retries: int | None = None) -> str:
    retries = _int_env("SEARCH_HTTP_RETRIES", 2) if max_retries is None else max(0, int(max_retries))
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
                                                   "Accept": "text/html"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
                return resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(_retry_delay_from_exc(exc, attempt))
                continue
            raise


def _http_url_ok(url: str) -> bool:
    return url.startswith("http://") or url.startswith("https://")


# ── temporal rewrite ──────────────────────────────────────────────────
_TEMPORAL = [
    (re.compile(r"\b(today|tonight|breaking|right now|past 24 hours|last 24 hours)\b", re.I), "day"),
    (re.compile(r"\b(this week|past week|last week|latest|recent(ly)?|this weekend)\b", re.I), "week"),
    (re.compile(r"\b(this month|past month|last month)\b", re.I), "month"),
    (re.compile(r"\b(this year|past year)\b", re.I), "year"),
]


def temporal_rewrite(query: str, category: str, time_range: str | None) -> tuple[str, str, str | None]:
    """Map relative-time words to a SearXNG time_range; news-ish phrasing promotes general->news."""
    if time_range or category not in ("general", "news"):
        return query, category, time_range
    for rx, tr in _TEMPORAL:
        if rx.search(query):
            if tr == "day" and category == "general" and re.search(r"\b(breaking|news|headlines)\b", query, re.I):
                category = "news"
            return query, category, tr
    return query, category, time_range


# ── cache ─────────────────────────────────────────────────────────────
def _cache_dir() -> Path:
    return Path(os.environ.get("SEARCH_CACHE_DIR") or (_george_dir() / "cache" / "search"))


def _cache_ttl(category: str, time_range: str | None) -> int:
    if category == "news" or time_range == "day":
        return TTL_NEWS
    if category == "science":
        return TTL_SCIENCE
    return TTL_DEFAULT


def _cache_key(query: str, category: str, max_results: int, time_range: str | None, engines: str | None) -> str:
    norm = " ".join(query.lower().split())
    raw = json.dumps([norm, category, max_results, time_range or "", engines or ""])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def cache_get(key: str, ttl: int) -> dict[str, Any] | None:
    if os.environ.get("SEARCH_NO_CACHE") == "1":
        return None
    f = _cache_dir() / f"{key}.json"
    try:
        st = f.stat()
        payload = json.loads(f.read_text(encoding="utf-8"))
        if time.time() - float(payload.get("stored_at", st.st_mtime)) > ttl:
            f.unlink(missing_ok=True)
            return None
        os.utime(f, None)  # LRU promote
        return payload
    except (OSError, ValueError):
        return None


def cache_put(key: str, payload: dict[str, Any]) -> None:
    if os.environ.get("SEARCH_NO_CACHE") == "1":
        return
    d = _cache_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{key}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({**payload, "stored_at": time.time()}), encoding="utf-8")
        tmp.replace(d / f"{key}.json")
        cap = max(16, _int_env("SEARCH_CACHE_CAPACITY", 512))
        files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for old in files[: max(0, len(files) - cap)]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


# ── budgets ───────────────────────────────────────────────────────────
def _budget_file() -> Path:
    return _george_dir() / "state" / "search_budget.json"


def _budget_load() -> dict[str, Any]:
    try:
        return json.loads(_budget_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _budget_save(b: dict[str, Any]) -> None:
    f = _budget_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(b, indent=1), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        pass


def budget_allows(provider: str) -> bool:
    b = _budget_load()
    today = time.strftime("%Y-%m-%d")
    used_today = int(b.get("daily", {}).get(today, {}).get(provider, 0))
    if provider == "brave":
        return used_today < _int_env("SEARCH_BRAVE_DAILY_BUDGET", 60)
    if provider == "serper":
        total = int(b.get("serper_total_used", 0))
        return (used_today < _int_env("SEARCH_SERPER_DAILY_BUDGET", 10)
                and total < _int_env("SEARCH_SERPER_TOTAL_BUDGET", 380))
    return True


def budget_charge(provider: str) -> None:
    b = _budget_load()
    today = time.strftime("%Y-%m-%d")
    daily = b.setdefault("daily", {})
    # keep 14 days of history
    for k in sorted(daily)[:-14]:
        daily.pop(k, None)
    day = daily.setdefault(today, {})
    day[provider] = int(day.get(provider, 0)) + 1
    if provider == "serper":
        b["serper_total_used"] = int(b.get("serper_total_used", 0)) + 1
    _budget_save(b)


# ── degraded engine reporting ─────────────────────────────────────────
def _report_degraded(degraded: list[dict[str, str]], recovered: set[str] | None = None) -> None:
    if not degraded and not recovered:
        return
    f = _george_dir() / "state" / "search_health.json"
    now = time.time()
    try:
        state = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    engines = state.setdefault("engines", {})
    changed = False
    for eng in (recovered or set()):
        if eng in engines:
            engines.pop(eng, None)
            changed = True
    fresh = []
    for d in degraded:
        prev = engines.get(d["engine"], {})
        if now - float(prev.get("last_emit", 0)) > 600:
            fresh.append(d)
            prev["last_emit"] = now
        prev.update({"last_seen": now, "reason": d.get("reason", ""),
                     "count": int(prev.get("count", 0)) + 1,
                     "consecutive": int(prev.get("consecutive", 0)) + 1})
        engines[d["engine"]] = prev
        changed = True
    if not changed:
        return
    state["updated"] = now
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        pass
    if fresh and os.environ.get("SEARCH_EMIT_EVENTS", "1") == "1":
        script = 'source "$1/lib/ipc/event_bus.sh" 2>/dev/null && event_bus_emit "$2" "$3" "$4"'
        try:
            subprocess.run(["bash", "-c", script, "_", str(_lodge_dir()), "search.engine_degraded",
                            json.dumps({"engines": fresh}), "search_router"],
                           check=False, timeout=5.0, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            pass


# ── providers ─────────────────────────────────────────────────────────
def _norm(title: str, url: str, content: str, engine: str, provider: str, **extra: Any) -> dict[str, Any]:
    return {"title": html.unescape(title or "Untitled").strip(), "url": url.strip(),
            "content": html.unescape(re.sub(r"<[^>]+>", "", content or "")).strip(),
            "engine": engine, "provider": provider, **extra}


def _extract_site_exclusions(query: str) -> tuple[str, set[str]]:
    """Strip `-site:<domain>` tokens from upstream query string and return (clean_query, excluded_hosts).
    Sending 10+ `-site:` operators to upstream scrapers triggers bot tarpits/decoy SERPs and bloats
    query length past the 80-char distillation threshold."""
    excluded: set[str] = set()
    for m in re.finditer(r"(?:^|\s)-site:([^\s]+)", query, re.I):
        dom = m.group(1).strip().lower().rstrip(".")
        if dom:
            excluded.add(dom)
    cleaned = re.sub(r"(?:^|\s)-site:[^\s]+", " ", query, flags=re.I)
    cleaned = " ".join(cleaned.split())
    return cleaned, excluded


def _keep(url: str, title: str = "", content: str = "", excluded_hosts: set[str] | None = None) -> bool:
    if not _http_url_ok(url):
        return False
    host = urllib.parse.urlparse(url).netloc.lower()
    if any(d in host for d in UNWANTED_DOMAINS):
        return False
    if excluded_hosts and any(ex in host for ex in excluded_hosts):
        return False
    combined = f"{url} {title} {content}"
    if ADULT_CONTENT_RE.search(combined):
        return False
    return True


def _health_load() -> dict[str, Any]:
    try:
        return json.loads((_george_dir() / "state" / "search_health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _health_save(state: dict[str, Any]) -> None:
    f = _george_dir() / "state" / "search_health.json"
    state["updated"] = time.time()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        pass


def _provider_in_cooldown(name: str) -> str:
    """Return cooldown reason if fallback provider (brave/ddg) is temporarily circuit-broken, else ''."""
    if os.environ.get("SEARCH_NO_PROVIDER_COOLDOWN") == "1":
        return ""
    prov = (_health_load().get("providers") or {}).get(name) or {}
    until = float(prov.get("cooldown_until") or 0.0)
    if until > time.time():
        return str(prov.get("reason") or "cooldown")
    return ""


def _provider_record_failure(name: str, reason: str, *, cooldown_sec: int, min_strikes: int = 1) -> None:
    if os.environ.get("SEARCH_NO_PROVIDER_COOLDOWN") == "1" or cooldown_sec <= 0:
        return
    state = _health_load()
    provs = state.setdefault("providers", {})
    now = time.time()
    cur = provs.get(name) or {}
    # Decay strike streak if last failure was > 15m ago
    strikes = int(cur.get("strikes") or 0) + 1 if (now - float(cur.get("last_fail") or 0.0)) < 900 else 1
    cur.update({"last_fail": now, "reason": reason, "strikes": strikes})
    if strikes >= max(1, int(min_strikes)):
        cur["cooldown_until"] = now + float(cooldown_sec)
    provs[name] = cur
    _health_save(state)


def _provider_record_ok(name: str) -> None:
    state = _health_load()
    provs = state.get("providers") or {}
    if name in provs:
        provs.pop(name, None)
        state["providers"] = provs
        _health_save(state)


def healthy_engines(engine_csv: str) -> str:
    """Drop SearXNG engines that failed repeatedly within SEARCH_ENGINE_COOLDOWN seconds (default 5 min).
    Requires >= SEARCH_ENGINE_FAIL_THRESHOLD (default 2) consecutive failures so one transient timeout
    never bans an engine, and always preserves a healthy multi-engine floor."""
    wanted = [e.strip() for e in engine_csv.split(",") if e.strip()]
    cooldown = _int_env("SEARCH_ENGINE_COOLDOWN", 300)
    threshold = max(1, _int_env("SEARCH_ENGINE_FAIL_THRESHOLD", 2))
    if cooldown <= 0:
        return ",".join(wanted)
    state = _health_load().get("engines", {})
    now = time.time()
    ok = []
    for e in wanted:
        info = state.get(e) or {}
        last_seen = float(info.get("last_seen") or 0.0)
        strikes = int(info.get("consecutive") or info.get("count") or 0)
        if strikes >= threshold and (now - last_seen) <= cooldown:
            continue
        ok.append(e)
    floor = min(4, max(2, len(wanted) // 2))
    if len(ok) < floor:
        ok = wanted
    return ",".join(ok)


def _resolve_searxng_engines(category: str, query: str, explicit_engines: str | None) -> str | None:
    """Resolve `engines=` param for SearXNG.
    - Explicit `--engines` or env override (`SEARCH_SEARXNG_ENGINES` / `SEARCH_SEARXNG_NEWS_ENGINES`) is honored & health-filtered.
    - Otherwise, when NO engine in the default pool is in cooldown, return None (omit `engines=`) so SearXNG
      uses its full enabled pool from configs/searxng/settings.yml with zero config drift.
    - When >=1 engine IS in cooldown, pass the filtered list so only cooled-down engines are excluded."""
    if explicit_engines:
        return explicit_engines
    if re.search(r"(?:^|\s)!\w", query):
        return None
    if category == "general":
        env_ov = os.environ.get("SEARCH_SEARXNG_ENGINES", "").strip()
        base_csv = env_ov or SEARXNG_GENERAL_ENGINES
        filtered = healthy_engines(base_csv)
        if env_ov or filtered != ",".join(e.strip() for e in base_csv.split(",") if e.strip()):
            return filtered
        return None
    if category == "news":
        env_ov = os.environ.get("SEARCH_SEARXNG_NEWS_ENGINES", "").strip()
        base_csv = env_ov or SEARXNG_NEWS_ENGINES
        filtered = healthy_engines(base_csv)
        if env_ov or filtered != ",".join(e.strip() for e in base_csv.split(",") if e.strip()):
            return filtered
        return None
    return None


def provider_searxng(query: str, category: str, max_results: int, time_range: str | None,
                     engines: str | None, excluded_hosts: set[str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, str]], int]:
    """Returns (results, degraded_engines, distinct_engine_count)."""
    base = (os.environ.get("SEARXNG_URL") or "http://127.0.0.1:8081").rstrip("/")
    if ":8081" in base or "searxng" in base:
        _pace_provider("searxng", float(os.environ.get("SEARCH_SEARXNG_PACE_S", "1.2")))
    params: dict[str, Any] = {"q": query, "format": "json", "categories": category, "safesearch": 2}
    eff_engines = _resolve_searxng_engines(category, query, engines)
    if eff_engines:
        params["engines"] = eff_engines
    if time_range:
        params["time_range"] = time_range
    data = _http_json(f"{base}/search?{urllib.parse.urlencode(params)}",
                      timeout=float(os.environ.get("SEARCH_SEARXNG_TIMEOUT", "9")))
    # SearXNG also lists *suspended* engines that were never queried (e.g. "google cse");
    # only engines we actually requested count as degraded for this search.
    requested = {e.strip() for e in str(params.get("engines", "")).split(",") if e.strip()}
    degraded = []
    for item in data.get("unresponsive_engines") or []:
        if isinstance(item, (list, tuple)) and item:
            name, reason = str(item[0]), (str(item[1]) if len(item) > 1 else "")
        elif isinstance(item, str):
            name, reason = item, ""
        else:
            continue
        if requested and name not in requested:
            continue
        degraded.append({"engine": name, "reason": reason})
    out, seen, engines_seen = [], set(), set()
    for it in data.get("results") or []:
        url = (it.get("url") or "").strip()
        if category == "images":
            url = url or it.get("img_src") or ""
        title_raw = it.get("title", "")
        content_raw = it.get("content", "")
        if not url or url in seen or not _keep(url, title_raw, content_raw, excluded_hosts):
            continue
        seen.add(url)
        engs = it.get("engines") or [it.get("engine") or "searxng"]
        engines_seen.update(engs)
        extra = {}
        if category == "images":
            extra = {"img_src": it.get("img_src") or "", "thumbnail": it.get("thumbnail_src") or it.get("img_src") or ""}
        if it.get("publishedDate"):
            extra["published"] = it.get("publishedDate")
        out.append(_norm(title_raw, url, content_raw, ",".join(engs), "searxng", **extra))
        if len(out) >= max_results:
            break
    return out, degraded, len(engines_seen)


def provider_brave(query: str, category: str, max_results: int, time_range: str | None,
                   excluded_hosts: set[str] | None = None) -> list[dict[str, Any]]:
    key = _get_key("BRAVE_SEARCH_API_KEY")
    if not key:
        raise LookupError("no BRAVE_SEARCH_API_KEY")
    base = (os.environ.get("BRAVE_API_BASE") or "https://api.search.brave.com/res/v1").rstrip("/")
    if "api.search.brave.com" in base:
        _pace_provider("brave", float(os.environ.get("SEARCH_BRAVE_PACE_S", "1.05")))
    kind = "news" if category == "news" else "web"
    params: dict[str, Any] = {"q": query, "count": min(max(max_results, 1), 20), "safesearch": "strict"}
    fresh = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}.get(time_range or "")
    if fresh:
        params["freshness"] = fresh
    data = _http_json(f"{base}/{kind}/search?{urllib.parse.urlencode(params)}",
                      headers={"X-Subscription-Token": key})
    items = (data.get("results") if kind == "news" else (data.get("web") or {}).get("results")) or []
    return [_norm(i.get("title", ""), i.get("url", ""), i.get("description", ""), "brave", "brave",
                  **({"published": i["age"]} if i.get("age") else {}))
            for i in items if _keep(i.get("url", ""), i.get("title", ""), i.get("description", ""), excluded_hosts)][:max_results]


def provider_serper(query: str, category: str, max_results: int, time_range: str | None,
                    excluded_hosts: set[str] | None = None) -> list[dict[str, Any]]:
    key = _get_key("SERPER_API_KEY") or _get_key("SERPER_API")
    if not key:
        raise LookupError("no SERPER_API_KEY")
    base = (os.environ.get("SERPER_API_BASE") or "https://google.serper.dev").rstrip("/")
    kind = "news" if category == "news" else "search"
    body: dict[str, Any] = {"q": query, "num": 10 if max_results <= 10 else 20}
    tbs = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}.get(time_range or "")
    if tbs:
        body["tbs"] = tbs
    data = _http_json(f"{base}/{kind}", headers={"X-API-KEY": key, "Content-Type": "application/json"},
                      data=json.dumps(body).encode())
    items = data.get("news" if kind == "news" else "organic") or []
    return [_norm(i.get("title", ""), i.get("link", ""), i.get("snippet", ""), "google", "serper")
            for i in items if _keep(i.get("link", ""), i.get("title", ""), i.get("snippet", ""), excluded_hosts)][:max_results]


_DDG_LINK = re.compile(r'<a[^>]+href="([^"]+)"[^>]*class=["\']result-link["\'][^>]*>(.*?)</a>'
                       r'|<a[^>]*class=["\']result-link["\'][^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
_DDG_SNIP = re.compile(r'<td[^>]*class=["\']result-snippet["\'][^>]*>(.*?)</td>', re.S | re.I)


def provider_ddg(query: str, category: str, max_results: int, time_range: str | None,
                 excluded_hosts: set[str] | None = None) -> list[dict[str, Any]]:
    base = os.environ.get("DDG_LITE_URL") or "https://lite.duckduckgo.com/lite/"
    params = {"q": query, "kp": "1"}
    df = {"day": "d", "week": "w", "month": "m", "year": "y"}.get(time_range or "")
    if df:
        params["df"] = df
    ddg_timeout = float(os.environ.get("SEARCH_DDG_TIMEOUT", "4.5"))
    ddg_retries = _int_env("SEARCH_DDG_RETRIES", 0)
    page = _http_text(f"{base}?{urllib.parse.urlencode(params)}", timeout=ddg_timeout, max_retries=ddg_retries)
    snippets = [re.sub(r"<[^>]+>", "", s).strip() for s in _DDG_SNIP.findall(page)]
    out = []
    for n, m in enumerate(_DDG_LINK.finditer(page)):
        href = m.group(1) or m.group(3) or ""
        title = re.sub(r"<[^>]+>", "", m.group(2) or m.group(4) or "")
        snip = snippets[n] if n < len(snippets) else ""
        if "uddg=" in href:
            href = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("uddg", [""])[0])
        if href.startswith("//"):
            href = "https:" + href
        if not _keep(href, title, snip, excluded_hosts) or "duckduckgo.com/y.js" in href:
            continue
        out.append(_norm(title, href, snip, "duckduckgo", "ddg"))
        if len(out) >= max_results:
            break
    return out


# ── router ────────────────────────────────────────────────────────────
def _resolve_caller(caller: str | None) -> str:
    if os.environ.get("LODGE_CRON_JOB"):
        return "cron"
    c = (caller or os.environ.get("SEARCH_CALLER") or "agent").lower()
    return c if c in VALID_CALLERS else "agent"


def _merge(primary: list[dict[str, Any]], extra: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    seen = {r["url"] for r in primary}
    merged = list(primary)
    for r in extra:
        if r["url"] not in seen:
            seen.add(r["url"])
            merged.append(r)
    return merged[:limit]


def search(query: str, category: str = "general", max_results: int = 8, time_range: str | None = None,
           engines: str | None = None, caller: str | None = None, use_cache: bool = True) -> dict[str, Any]:
    """Route a search. Always returns a dict; `results` may be empty (never raises on network errors)."""
    raw_query = " ".join((query or "").split())[:600]
    clean_query, excluded_hosts = _extract_site_exclusions(raw_query)
    query = clean_query[:400]
    category = {"code": "it", "academic": "science", "papers": "science"}.get(category, category)
    category = category if category in VALID_CATEGORIES else "general"
    max_results = max(1, min(int(max_results or 8), 30))
    time_range = time_range if time_range in VALID_TIME_RANGES else None
    if engines and not re.fullmatch(r"[A-Za-z0-9 ._,-]{1,200}", engines):
        engines = None
    caller = _resolve_caller(caller)
    q, category, time_range = temporal_rewrite(query, category, time_range)
    q = distill(q)

    out: dict[str, Any] = {"query": query, "category": category, "time_range": time_range,
                           "caller": caller, "provider": None, "providers_tried": [],
                           "degraded": [], "cached": False, "results": []}
    if not q:
        return out

    key = _cache_key(q, category, max_results, time_range, engines)
    if use_cache:
        hit = cache_get(key, _cache_ttl(category, time_range))
        if hit and hit.get("results"):
            filtered = [
                r for r in hit.get("results", [])
                if _keep(r.get("url", ""), r.get("title", ""), r.get("content", ""), excluded_hosts)
            ]
            if filtered:
                hit["results"] = filtered
                hit.update({"cached": True, "caller": caller})
                hit.pop("stored_at", None)
                return hit

    min_results = _int_env("SEARCH_MIN_RESULTS", 3)
    min_engines = _int_env("SEARCH_MIN_ENGINES", 2)
    results: list[dict[str, Any]] = []
    providers: list[str] = []

    def tried(name: str, status: str, count: int = 0) -> None:
        out["providers_tried"].append({"name": name, "status": status, "count": count})

    # 1. SearXNG (keyless)
    if os.environ.get("USE_SEARXNG", "1") != "0":
        try:
            sx, degraded, n_eng = provider_searxng(q, category, max_results, time_range, engines, excluded_hosts)
            out["degraded"] = degraded
            active_good = {eng.strip() for r in sx for eng in str(r.get("engine", "")).split(",") if eng.strip()} - {d["engine"] for d in degraded}
            _report_degraded(degraded, recovered=active_good)
            floor_ok = len(sx) >= min(min_results, max_results) and (n_eng >= min_engines or category != "general" or bool(engines))
            tried("searxng", "ok" if floor_ok else ("thin" if sx else "empty"), len(sx))
            results = sx
            if sx:
                providers.append("searxng")
            if floor_ok:
                out.update(provider="searxng", results=results)
                cache_put(key, out)
                return out
        except (OSError, ValueError, urllib.error.URLError) as exc:
            tried("searxng", f"error: {type(exc).__name__}")
            out["degraded"] = [{"engine": "searxng", "reason": "unreachable"}]

    if category == "images":
        out.update(provider="+".join(providers) or None, results=results)
        return out

    # 2..4: Brave -> Serper (operator/discord only, never cron) -> DDG
    chain = [("brave", provider_brave)]
    if caller in ("operator", "discord") and os.environ.get("SEARCH_DISABLE_SERPER") != "1":
        chain.append(("serper", provider_serper))
    chain.append(("ddg", provider_ddg))
    for name, fn in chain:
        if name in ("brave", "serper") and not budget_allows(name):
            tried(name, "budget_exhausted")
            continue
        cd_reason = _provider_in_cooldown(name)
        if cd_reason:
            tried(name, f"cooldown:{cd_reason}")
            continue
        try:
            got = fn(q, category, max_results, time_range, excluded_hosts)
            _provider_record_ok(name)
            if name in ("brave", "serper"):
                budget_charge(name)
            tried(name, "ok" if got else "empty", len(got))
            if got:
                results = _merge(results, got, max_results)
                providers.append(name)
                if len(results) >= min(min_results, max_results):
                    break
        except LookupError:
            tried(name, "no_key")
        except urllib.error.HTTPError as exc:
            if name in ("brave", "serper") and exc.code in (401, 402, 403):
                _provider_record_failure(
                    name, f"http_{exc.code}",
                    cooldown_sec=_int_env("SEARCH_BRAVE_AUTH_COOLDOWN", 21600),
                    min_strikes=1,
                )
            elif name == "ddg":
                _provider_record_failure(
                    name, f"http_{exc.code}",
                    cooldown_sec=_int_env("SEARCH_DDG_COOLDOWN", 600),
                    min_strikes=2,
                )
            tried(name, f"error: HTTPError:{exc.code}")
        except (OSError, ValueError, urllib.error.URLError) as exc:
            if name == "ddg":
                _provider_record_failure(
                    name, type(exc).__name__,
                    cooldown_sec=_int_env("SEARCH_DDG_COOLDOWN", 600),
                    min_strikes=2,
                )
            tried(name, f"error: {type(exc).__name__}")

    out.update(provider="+".join(providers) or None, results=results)
    if results:
        cache_put(key, out)
    return out


def results_list(query: str, category: str = "general", max_results: int = 8, time_range: str | None = None,
                 engines: str | None = None, caller: str | None = None) -> list[dict[str, Any]]:
    """Drop-in list-of-dicts for legacy callers (title/url/content/engine keys)."""
    return search(query, category, max_results, time_range, engines, caller)["results"]


def search_searxng_compat(query: str, categories: str = "general", max_results: int = 10,
                          time_range: str | None = None, engines: str | None = None,
                          **_ignored: Any) -> list[dict[str, Any]]:
    """Signature-compatible replacement for searxng_backend.search_searxng."""
    return results_list(query, categories, max_results, time_range, engines)


def distill(query: str) -> str:
    """Long natural-language prompts -> keyword query (reuses searxng_backend.distill_search_query)."""
    if len(query) <= 80 and not re.search(r"\b(please|search for|look up|investigate|find out)\b", query, re.I):
        return query
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from searxng_backend import distill_search_query  # noqa: E402

        return distill_search_query(query) or query
    except Exception:
        return query


def format_text(res: dict[str, Any]) -> str:
    lines = []
    for i, r in enumerate(res.get("results") or [], 1):
        lines.append(f"[{i}] {r['title']} [{r.get('engine') or r.get('provider')}]")
        lines.append(f"    {r['url']}")
        if r.get("content"):
            lines.append(f"    {r['content'][:400]}")
        lines.append("")
    meta = f"(search: provider={res.get('provider') or 'none'}"
    if res.get("cached"):
        meta += ", cached"
    if res.get("time_range"):
        meta += f", time_range={res['time_range']}"
    meta += ")"
    lines.append(meta)
    if res.get("degraded"):
        names = ",".join(d["engine"] for d in res["degraded"])
        lines.append(f"⚠ DEGRADED search engines: {names}")
    return "\n".join(lines)


def probe_searxng_engines(query: str = "Cardano Minswap DEX liquidity protocol") -> dict[str, Any]:
    """Live-test candidate SearXNG engines for responsiveness, relevance, and decoy-SERP poisoning."""
    base = (os.environ.get("SEARXNG_URL") or "http://127.0.0.1:8081").rstrip("/")
    candidates = ["duckduckgo", "startpage", "mojeek", "yahoo", "mwmbl", "marginalia",
                  "wikipedia", "zapmeta", "qwant", "google", "bing"]
    req_tokens = {t.lower() for t in re.findall(r"[a-z0-9]{3,}", query)}
    report: dict[str, Any] = {"query": query, "engines": {}}
    recovered: set[str] = set()
    for eng in candidates:
        t0 = time.time()
        url = f"{base}/search?{urllib.parse.urlencode({'q': query, 'format': 'json', 'engines': eng, 'safesearch': 2})}"
        try:
            data = _http_json(url, timeout=6.0)
            dt = round(time.time() - t0, 2)
            res = data.get("results") or []
            unresp = [x[1] for x in (data.get("unresponsive_engines") or []) if isinstance(x, (list, tuple)) and x and x[0] == eng]
            poisoned = 0
            relevant = 0
            for it in res:
                comb = f"{it.get('url', '')} {it.get('title', '')} {it.get('content', '')}".lower()
                if not _keep(it.get("url", ""), it.get("title", ""), it.get("content", "")):
                    poisoned += 1
                if any(tok in comb for tok in req_tokens):
                    relevant += 1
            status = "healthy" if (res and relevant > 0 and poisoned == 0 and not unresp) else (
                "poisoned_or_decoy" if (res and (poisoned > 0 or relevant == 0)) else "denied_or_empty"
            )
            if status == "healthy":
                recovered.add(eng)
            report["engines"][eng] = {"status": status, "count": len(res), "relevant": relevant,
                                      "poisoned": poisoned, "latency_s": dt, "errors": unresp}
        except Exception as exc:
            report["engines"][eng] = {"status": "error", "error": type(exc).__name__}
    if recovered:
        _report_degraded([], recovered=recovered)
    return report


def batch_search(
    queries: list[str],
    category: str = "general",
    max_results: int = 5,
    time_range: str | None = None,
    engines: str | None = None,
    caller: str | None = None,
    use_cache: bool = True,
    pace_s: float = 1.2,
) -> dict[str, Any]:
    """Run up to 8 queries sequentially with polite pacing to avoid upstream rate-limiting & burst degradation."""
    clean_qs = [" ".join(str(q or "").split())[:400] for q in (queries or []) if str(q or "").strip()][:8]
    max_results = max(1, min(int(max_results or 5), 10))
    pace = max(0.0, min(5.0, float(pace_s)))
    items: list[dict[str, Any]] = []
    total_hits = 0
    for idx, q in enumerate(clean_qs):
        if idx > 0 and pace > 0 and os.environ.get("SEARCH_NO_PACE") != "1":
            # Skip sleep if the previous query was served from cache
            if items and not items[-1].get("cached"):
                time.sleep(pace)
        res = search(q, category, max_results, time_range, engines, caller, use_cache)
        hits = res.get("results") or []
        total_hits += len(hits)
        items.append({
            "query": q,
            "provider": res.get("provider"),
            "cached": bool(res.get("cached")),
            "count": len(hits),
            "degraded": res.get("degraded") or [],
            "results": [
                {
                    "title": str(h.get("title") or "")[:120],
                    "url": str(h.get("url") or ""),
                    "content": str(h.get("content") or "").replace("\n", " ")[:200],
                    "engine": str(h.get("engine") or h.get("provider") or ""),
                }
                for h in hits[:max_results]
            ],
        })
    return {"ok": total_hits > 0, "query_count": len(items), "total_hits": total_hits, "batches": items}


def format_batch_text(doc: dict[str, Any]) -> str:
    lines: list[str] = []
    for bi, b in enumerate(doc.get("batches") or [], 1):
        prov = b.get("provider") or "none"
        cached = ", cached" if b.get("cached") else ""
        lines.append(f"== [{bi}] {b.get('query', '')} (provider={prov}{cached}, hits={b.get('count', 0)}) ==")
        for ri, r in enumerate(b.get("results") or [], 1):
            lines.append(f"  [{ri}] {r.get('title', '')} [{r.get('engine', '')}]")
            lines.append(f"      {r.get('url', '')}")
            if r.get("content"):
                lines.append(f"      {r['content']}")
        if not b.get("results"):
            lines.append("  (no results)")
        lines.append("")
    return "\n".join(lines).strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Blue Lodge unified search router")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("--query", required=True)
    s.add_argument("--category", default="general")
    s.add_argument("--max-results", type=int, default=8)
    s.add_argument("--time-range", default=None)
    s.add_argument("--engines", default=None)
    s.add_argument("--caller", default=None)
    s.add_argument("--no-cache", action="store_true")
    s.add_argument("--format", choices=["json", "text"], default="json")
    b = sub.add_parser("batch")
    b.add_argument("--queries-json", required=True, help="JSON array of up to 8 query strings")
    b.add_argument("--category", default="general")
    b.add_argument("--max-results", type=int, default=5)
    b.add_argument("--time-range", default=None)
    b.add_argument("--engines", default=None)
    b.add_argument("--caller", default=None)
    b.add_argument("--pace", type=float, default=1.2)
    b.add_argument("--no-cache", action="store_true")
    b.add_argument("--format", choices=["json", "text"], default="text")
    sub.add_parser("health")
    sub.add_parser("budget")
    p = sub.add_parser("probe-engines")
    p.add_argument("--query", default="Cardano Minswap DEX liquidity protocol")
    a = ap.parse_args(argv)
    if a.cmd == "search":
        res = search(a.query, a.category, a.max_results, a.time_range, a.engines, a.caller, not a.no_cache)
        print(json.dumps(res) if a.format == "json" else format_text(res))
        return 0 if res["results"] else 1
    if a.cmd == "batch":
        try:
            qs = json.loads(a.queries_json)
            if not isinstance(qs, list):
                qs = [str(qs)]
        except ValueError:
            qs = [a.queries_json]
        res = batch_search(qs, a.category, a.max_results, a.time_range, a.engines, a.caller, not a.no_cache, a.pace)
        print(json.dumps(res) if a.format == "json" else format_batch_text(res))
        return 0 if res["total_hits"] > 0 else 1
    if a.cmd == "health":
        try:
            print((_george_dir() / "state" / "search_health.json").read_text(encoding="utf-8"))
        except OSError:
            print("{}")
        return 0
    if a.cmd == "budget":
        print(json.dumps(_budget_load(), indent=1))
        return 0
    if a.cmd == "probe-engines":
        print(json.dumps(probe_searxng_engines(a.query), indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
