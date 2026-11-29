#!/usr/bin/env python3
"""Standardized Micro-Benchmark & Authenticated Probe for Blue Lodge Endpoints.

Measures per-endpoint:
  - Reachability & auth state (online | auth_failed | offline)
  - TTFT (ms) & streaming generation throughput (tok/s)
  - Structured JSON tool-call compliance (tool_json_ok)
  - Optional 1x1 PNG multimodal vision smoke test (vision_ok)
  - Supports Bearer auth via secret_ref (.george/keys.conf) and optional mTLS client certs
  - Persists results into .george/endpoints.json without exposing secrets

Stdlib only. Never prints or stores raw API keys.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import endpoints_store as store  # noqa: E402

# Valid 1x1 transparent PNG (67 bytes) for multimodal vision capability probe
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def build_ssl_context(tls: dict[str, Any] | None) -> ssl.SSLContext | None:
    if not isinstance(tls, dict) or not tls.get("enabled"):
        return None
    ctx = ssl.create_default_context()
    ca = (tls.get("ca_file") or "").strip()
    if ca and os.path.isfile(ca):
        ctx.load_verify_locations(cafile=ca)
    cert = (tls.get("cert_file") or "").strip()
    key = (tls.get("key_file") or "").strip()
    if cert and os.path.isfile(cert):
        ctx.load_cert_chain(certfile=cert, keyfile=(key if key and os.path.isfile(key) else None))
    return ctx


def build_auth_headers(ep: dict[str, Any], *, extra: dict[str, str] | None = None) -> dict[str, str]:
    hdr = {"User-Agent": "blue-lodge-endpoint-probe/2.0"}
    if extra:
        hdr.update(extra)
    auth = ep.get("auth") or {}
    if auth.get("type") == "bearer" and auth.get("secret_ref"):
        tok = store.resolve_secret_value(str(auth["secret_ref"]))
        if tok:
            hdr["Authorization"] = f"Bearer {tok}"
    return hdr


def _http_json(url: str, headers: dict[str, str], *, timeout: float = 5.0,
               ssl_ctx: ssl.SSLContext | None = None, payload: dict[str, Any] | None = None) -> tuple[int | None, Any, int, str]:
    t0 = time.monotonic()
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_hdr = dict(headers)
    if data is not None:
        req_hdr["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_hdr, method=("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            raw = resp.read(512 * 1024)
            ms = int((time.monotonic() - t0) * 1000)
            try:
                return resp.status, json.loads(raw.decode("utf-8", "replace")), ms, ""
            except ValueError:
                return resp.status, raw.decode("utf-8", "replace"), ms, ""
    except urllib.error.HTTPError as e:
        ms = int((time.monotonic() - t0) * 1000)
        return e.code, None, ms, f"HTTP {e.code}"
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        return None, None, ms, str(e)[:160]


def probe_endpoint(ep: dict[str, Any], *, timeout: float = 4.0) -> dict[str, Any]:
    """Provider-aware authenticated probe (llama.cpp, Ollama, OpenAI-compat/OpenRouter/Cloud)."""
    base = str(ep.get("url") or "").rstrip("/")
    prov = (ep.get("provider") or "llama.cpp").lower()
    kind = (ep.get("kind") or "standalone_shared").lower()
    hdr = build_auth_headers(ep)
    ssl_ctx = build_ssl_context(ep.get("tls"))

    out: dict[str, Any] = {
        "id": ep.get("id"),
        "online": False,
        "auth_state": "ok",
        "provider_detected": None,
        "latency_ms": None,
        "live_model": None,
        "live_ctx": None,
        "slots_total": None,
        "slots_busy": None,
        "loaded_adapters": [],
        "models_available": [],
        "error": None,
    }

    # Check missing secret_ref upfront
    auth = ep.get("auth") or {}
    if auth.get("type") == "bearer" and auth.get("secret_ref") and "Authorization" not in hdr:
        out["auth_state"] = "missing_key"
        out["error"] = f"Secret '{auth['secret_ref']}' not set in .george/keys.conf"

    if prov == "ollama":
        code, body, ms, err = _http_json(f"{base}/api/tags", hdr, timeout=timeout, ssl_ctx=ssl_ctx)
        out["latency_ms"] = ms
        if code == 200 and isinstance(body, dict):
            out["online"] = True
            out["provider_detected"] = "ollama"
            names = [m.get("name") for m in (body.get("models") or []) if isinstance(m, dict) and m.get("name")]
            out["models_available"] = names[:20]
            if names:
                out["live_model"] = names[0]
        elif code in (401, 403):
            out["auth_state"] = "auth_failed"
            out["error"] = f"HTTP {code} authentication failed"
        else:
            out["error"] = err or f"HTTP {code}"
        return out

    # For llama.cpp / local / LAN: probe /health, /props, /slots, /lora-adapters first
    if kind != "cloud_api" and prov in ("llama.cpp", "metal-mlx"):
        code, hbody, ms, err = _http_json(f"{base}/health", hdr, timeout=timeout, ssl_ctx=ssl_ctx)
        if code == 200:
            out["online"] = True
            out["latency_ms"] = ms
        elif code in (401, 403):
            out["auth_state"] = "auth_failed"
            out["error"] = f"HTTP {code} authentication failed"
            return out
        c_p, props, ms_p, _ = _http_json(f"{base}/props", hdr, timeout=timeout, ssl_ctx=ssl_ctx)
        if c_p == 200 and isinstance(props, dict):
            out["online"] = True
            out["provider_detected"] = "llama.cpp"
            out["latency_ms"] = out["latency_ms"] or ms_p
            dgs = props.get("default_generation_settings") or {}
            if isinstance(dgs.get("n_ctx") or props.get("n_ctx"), int):
                out["live_ctx"] = dgs.get("n_ctx") or props.get("n_ctx")
            mp = props.get("model_path")
            if isinstance(mp, str) and mp:
                out["live_model"] = os.path.basename(mp).removesuffix(".gguf")
            c_s, slots, _, _ = _http_json(f"{base}/slots", hdr, timeout=timeout, ssl_ctx=ssl_ctx)
            if c_s == 200 and isinstance(slots, list):
                out["slots_total"] = len(slots)
                out["slots_busy"] = sum(1 for s in slots if isinstance(s, dict) and (s.get("is_processing") or s.get("state") == 1))
            c_l, loras, _, _ = _http_json(f"{base}/lora-adapters", hdr, timeout=timeout, ssl_ctx=ssl_ctx)
            if c_l == 200 and isinstance(loras, list):
                out["loaded_adapters"] = [
                    f"{os.path.basename(str(l.get('path') or ''))}:{l.get('scale', 1.0)}"
                    for l in loras if isinstance(l, dict) and l.get("path")
                ]

    # OpenAI-compatible /v1/models check (cloud_api, vllm, lmstudio, openrouter, or fallback)
    models_url = f"{base}/models" if base.endswith("/v1") or base.endswith("/openai") else f"{base}/v1/models"
    if not out["online"] or out["live_model"] is None:
        code, body, ms, err = _http_json(models_url, hdr, timeout=timeout, ssl_ctx=ssl_ctx)
        if out["latency_ms"] is None:
            out["latency_ms"] = ms
        if code == 200 and isinstance(body, dict):
            out["online"] = True
            out["provider_detected"] = out["provider_detected"] or prov or "openai-compat"
            items = body.get("data") or []
            ids = [str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")]
            out["models_available"] = ids[:25]
            if ids and out["live_model"] is None:
                out["live_model"] = os.path.basename(ids[0]).removesuffix(".gguf")
        elif code in (401, 403):
            out["auth_state"] = "auth_failed"
            out["error"] = f"HTTP {code} authentication failed"
        elif not out["online"]:
            out["error"] = err or f"HTTP {code}"
    return out


def benchmark_endpoint(ep_id: str, *, include_vision: bool = False, timeout: float = 45.0, save: bool = True) -> dict[str, Any]:
    data = store.load_store()
    ep = data["endpoints"].get(ep_id)
    if not ep:
        raise ValueError(f"endpoint {ep_id!r} not found")

    probe = probe_endpoint(ep, timeout=min(5.0, timeout))
    if not probe["online"]:
        return {"status": "error", "endpoint_id": ep_id, "probe": probe, "message": probe.get("error") or "endpoint offline"}

    base = str(ep["url"]).rstrip("/")
    chat_url = f"{base}/chat/completions" if base.endswith("/v1") or base.endswith("/openai") else f"{base}/v1/chat/completions"
    model = ep.get("model") or probe.get("live_model") or "default"
    hdr = build_auth_headers(ep, extra={
        "Content-Type": "application/json",
        "X-Lodge-Node-Id": data["node_profile"]["node_id"],
        "X-Lodge-Compute-Class": data["node_profile"]["compute_class"],
        "X-Lodge-Task-Id": f"bench_{ep_id}",
        "X-Lodge-Priority": "50",
    })
    ssl_ctx = build_ssl_context(ep.get("tls"))

    # 1. Streaming TTFT + tok/s + JSON tool-compliance probe
    prompt_body = {
        "model": model,
        "stream": True,
        "max_tokens": 96,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": "Respond ONLY with a valid compact JSON object: {\"ok\": true, \"tool\": \"ping\", \"items\": [1, 2, 3]}"},
            {"role": "user", "content": "Return the exact JSON object requested."},
        ],
    }

    t0 = time.monotonic()
    ttft_ms: int | None = None
    chunks = 0
    full_text = ""
    usage_toks: int | None = None
    req = urllib.request.Request(chat_url, data=json.dumps(prompt_body).encode("utf-8"), headers=hdr, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload_s = line[5:].strip()
                if payload_s == "[DONE]":
                    break
                try:
                    ev = json.loads(payload_s)
                except ValueError:
                    continue
                if isinstance(ev.get("usage"), dict) and ev["usage"].get("completion_tokens"):
                    usage_toks = int(ev["usage"]["completion_tokens"])
                choices = ev.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    tok_txt = delta.get("content") or delta.get("reasoning_content") or ""
                    if tok_txt:
                        if ttft_ms is None:
                            ttft_ms = int((time.monotonic() - t0) * 1000)
                        chunks += 1
                        if delta.get("content"):
                            full_text += str(delta["content"])
    except Exception as e:
        return {"status": "error", "endpoint_id": ep_id, "probe": probe, "message": f"benchmark request failed: {e}"}

    elapsed_s = max(0.01, time.monotonic() - t0)
    gen_s = max(0.01, elapsed_s - ((ttft_ms or 0) / 1000.0))
    est_tokens = usage_toks if usage_toks is not None else max(chunks, len(full_text.split()))
    tok_per_sec = round(est_tokens / gen_s, 1) if est_tokens > 0 else 0.0

    # Check JSON compliance
    tool_json_ok = False
    cleaned = full_text.strip()
    if "```" in cleaned:
        cleaned = cleaned.split("```", 2)[1].lstrip("json").strip()
    m_start = cleaned.find("{")
    m_end = cleaned.rfind("}")
    if m_start >= 0 and m_end > m_start:
        try:
            parsed = json.loads(cleaned[m_start:m_end + 1])
            tool_json_ok = isinstance(parsed, dict) and parsed.get("ok") is True and parsed.get("tool") == "ping"
        except ValueError:
            tool_json_ok = False

    vision_ok: bool | None = None
    if include_vision or (ep.get("capabilities") or {}).get("vision"):
        v_body = {
            "model": model,
            "stream": False,
            "max_tokens": 16,
            "temperature": 0.0,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "Reply OK if you received the image."},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_TINY_PNG_B64}"}},
                ],
            }],
        }
        vc, vb, _, _ = _http_json(chat_url, hdr, timeout=min(20.0, timeout), ssl_ctx=ssl_ctx, payload=v_body)
        vision_ok = (vc == 200 and isinstance(vb, dict) and bool(vb.get("choices")))

    bench_rec = {
        "ttft_ms": ttft_ms if ttft_ms is not None else int(elapsed_s * 1000),
        "tok_per_sec": tok_per_sec,
        "tool_json_ok": tool_json_ok,
        "vision_ok": vision_ok,
        "tested_at": dt.datetime.now().isoformat(timespec="seconds"),
    }
    if save:
        fresh = store.load_store()
        if ep_id in fresh["endpoints"]:
            fresh["endpoints"][ep_id]["benchmark"] = bench_rec
            if probe.get("loaded_adapters"):
                fresh["endpoints"][ep_id]["capabilities"]["loaded_adapters"] = probe["loaded_adapters"]
            if vision_ok is not None:
                fresh["endpoints"][ep_id]["capabilities"]["vision"] = bool(vision_ok)
            store.save_store(fresh, sync_legacy=False)

    return {
        "status": "ok",
        "endpoint_id": ep_id,
        "model": model,
        "probe": probe,
        "benchmark": bench_rec,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Blue Lodge Endpoint Probe & Micro-Benchmark")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_pr = sub.add_parser("probe"); p_pr.add_argument("id"); p_pr.add_argument("--timeout", type=float, default=4.0)
    p_bm = sub.add_parser("bench"); p_bm.add_argument("id", nargs="?", default=None); p_bm.add_argument("--vision", action="store_true"); p_bm.add_argument("--timeout", type=float, default=45.0)
    sub.add_parser("probe-all").add_argument("--timeout", type=float, default=3.0)
    a = ap.parse_args()
    try:
        if a.cmd == "probe":
            d = store.load_store()
            if a.id not in d["endpoints"]:
                raise ValueError(f"endpoint {a.id!r} not found")
            print(json.dumps(probe_endpoint(d["endpoints"][a.id], timeout=a.timeout), indent=2))
            return 0
        if a.cmd == "probe-all":
            from concurrent.futures import ThreadPoolExecutor
            d = store.load_store()
            eps = list(d["endpoints"].values())
            with ThreadPoolExecutor(max_workers=max(1, min(8, len(eps)))) as ex:
                res = list(ex.map(lambda e: probe_endpoint(e, timeout=a.timeout) if e.get("enabled") else {"id": e["id"], "online": False, "auth_state": "disabled"}, eps))
            print(json.dumps({"status": "ok", "results": res}, indent=2))
            return 0
        if a.cmd == "bench":
            if a.id:
                res = benchmark_endpoint(a.id, include_vision=a.vision, timeout=a.timeout)
                print(json.dumps(res, indent=2))
                return 0 if res.get("status") == "ok" else 1
            d = store.load_store()
            results = {}
            for eid, ep in d.get("endpoints", {}).items():
                if ep.get("enabled"):
                    results[eid] = benchmark_endpoint(eid, include_vision=a.vision, timeout=a.timeout)
            print(json.dumps({"status": "ok", "results": results}, indent=2))
            return 0
    except Exception as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
