#!/usr/bin/env python3
"""
P0 trading safety checks (offline). Each check prints one line: "<name> PASS|FAIL <detail>".

Every guard on the money path must FAIL CLOSED: a missing config, an unreadable ledger,
or unavailable market data must block new risk, never permit it. No network is used;
all data sources are monkeypatched.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("CARDANO_TEST_MODE", "1")

RESULTS = []


def check(name):
    def deco(fn):
        try:
            ok, detail = fn()
        except Exception as e:  # a crash is a failure, never a pass
            ok, detail = False, f"{type(e).__name__}: {e}"
        RESULTS.append(ok)
        print(f"{name} {'PASS' if ok else 'FAIL'} {detail}")
        return fn
    return deco


# ── 1. Retired pre-Open-Cardano-Rails modules remain absent ─────────────────────
@check("retired_legacy_traders_absent")
def _():
    retired = [
        "lib/tools/cardano_cointegration_reactor.py",
        "lib/tools/cardano_market_maker.py",
        "lib/tools/cardano_arbitrage_searcher.py",
        "lib/tools/cardano_arbitrage_graph.sh",
    ]
    present = [p for p in retired if (REPO / p).exists()]
    return not present, f"unexpectedly present: {present}" if present else "all retired modules absent"


# ── 2. Open Cardano Rails fail-closed policy & watcher guards ─────────────────
@check("policy_corrupt_file_fails_closed")
def _():
    from lib.tools.trading import policy as tp
    with tempfile.TemporaryDirectory() as d:
        bad_pol = Path(d) / "trading_policy.json"
        bad_pol.write_text("{corrupt json", encoding="utf-8")
        p = tp.load_policy(bad_pol)
        live = bool((p.get("execution") or {}).get("live"))
    return live is False, f"execution.live={live}"


@check("watcher_wallet_unavailable_fails_closed")
def _():
    from lib.tools.trading import watcher, plans
    with tempfile.TemporaryDirectory() as d:
        orig_env = {k: os.environ.get(k) for k in ("GEORGE_DIR", "TRADING_DB_PATH", "ESCALATIONS_DB_PATH", "MARKET_DB_PATH")}
        orig_ctx = plans._context
        os.environ["GEORGE_DIR"] = d
        os.environ["TRADING_DB_PATH"] = str(Path(d) / "t.db")
        os.environ["ESCALATIONS_DB_PATH"] = str(Path(d) / "e.db")
        os.environ["MARKET_DB_PATH"] = str(Path(d) / "m.db")
        plans._context = lambda pol, assets, check_chain=True: (
            {"wallet_ada": None, "equity_ada": None, "positions": {}, "warnings": ["wallet missing"]},
            {},
        )
        try:
            res = watcher.tick(dry_run=True)
        finally:
            plans._context = orig_ctx
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    ok = (
        res.get("portfolio") == "unavailable"
        and res.get("equity", {}).get("equity_ada") is None
        and res.get("auto", {}).get("status") == "skipped"
        and bool(res.get("portfolio_warnings"))
    )
    return ok, f"portfolio={res.get('portfolio')} equity={res.get('equity', {}).get('equity_ada')} auto={res.get('auto')}"


# ── 3. Market dimensions ──────────────────────────────────────────────────────
def _patched_series(cmd, value):
    orig = cmd.md.load_series
    cmd.md.load_series = lambda *a, **k: value
    return orig


@check("cpmm_no_fabricated_reserve")
def _():
    from lib.tools import cardano_market_dimensions as cmd
    orig = _patched_series(cmd, {"status": "unavailable", "reason": "offline"})
    try:
        c = cmd.compute_cpmm_curve("SNEK", [100.0])
        clr = cmd.pre_trade_clearance("SNEK", 100.0, "buy")
    finally:
        cmd.md.load_series = orig
    ok = c["status"] == "unavailable" and c["curve"][0]["slippage_pct"] is None and clr["clearance"] == "NO_GO"
    return ok, f"cpmm={c['status']} clearance={clr['clearance']}"


@check("cpmm_includes_pool_fee_and_unknown_queue_not_blocking")
def _():
    from lib.tools import cardano_market_dimensions as cmd
    pool = {"price_ada": 0.0035, "reserve_ada_est": 2_000_000.0, "dex": "minswap-cardano"}
    orig = _patched_series(cmd, {"status": "ok", "pool": pool, "all_pools": [pool]})
    try:
        c = cmd.compute_cpmm_curve("SNEK", [300.0])
        clr = cmd.pre_trade_clearance("SNEK", 300.0, "buy")
        bq = cmd.inspect_batcher_queue("SNEK")
    finally:
        cmd.md.load_series = orig
    slip = c["curve"][0]["slippage_pct"]
    ok = 0.30 <= slip < 0.35 and bq["status"] == "UNKNOWN" and bq["pending_swaps"] is None and clr["clearance"] == "GO"
    return ok, f"slippage={slip}% queue={bq['status']} clearance={clr['clearance']}"


@check("congested_queue_is_no_go")
def _():
    from lib.tools import cardano_market_dimensions as cmd
    pool = {"price_ada": 0.0035, "reserve_ada_est": 2_000_000.0, "dex": "minswap-cardano"}
    orig_s = _patched_series(cmd, {"status": "ok", "pool": pool, "all_pools": [pool]})
    orig_q = cmd.inspect_batcher_queue
    cmd.inspect_batcher_queue = lambda a: {"status": "CONGESTED", "pending_swaps": 40, "estimated_latency_s": 140}
    try:
        clr = cmd.pre_trade_clearance("SNEK", 50.0, "buy")
    finally:
        cmd.md.load_series, cmd.inspect_batcher_queue = orig_s, orig_q
    return clr["clearance"] == "NO_GO", clr["clearance"]


# ── 4. Token registry is the single source of truth ───────────────────────────
@check("token_registry_consistent")
def _():
    from lib.tools.quant import tokens as t, market_data as md
    from lib.tools.cardano_dex_swapper import TOKEN_METADATA
    from lib.tools.trading import policy as tp
    real_min = "29d222ce763455e3d7a09a665ce554f00ac89d2e99a1a83d267170c64d494e"
    bad = []
    if t.unit("MIN") != real_min:
        bad.append("registry MIN")
    for s in t.symbols():
        if md.KNOWN_ASSETS[s]["unit"] != t.unit(s):
            bad.append(f"market_data {s}")
        if TOKEN_METADATA[s]["unit"] != t.unit(s):
            bad.append(f"swapper {s}")
    pol = tp.load_policy()
    for s in (pol.get("assets") or {}):
        if s.upper() != "ADA" and s.upper() not in md.KNOWN_ASSETS:
            bad.append(f"policy unknown asset {s}")
    return not bad, ",".join(bad) or "all active Open Cardano Rails modules agree"


if __name__ == "__main__":
    sys.exit(0 if all(RESULTS) else 1)
