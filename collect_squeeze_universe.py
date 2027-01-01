#!/usr/bin/env python3
"""
GOAT Crypto Hub — Public 5-Venue Perpetual Universe Collector ($0/month)
Strictly RAW public market data only (ZERO scoring, ZERO Bayesian weights, ZERO trade thresholds).
Aggregates Bybit + Gate + Bitget + Hyperliquid + OKX perpetual OI/Volume/Funding + CoinPaprika supply
into compact `squeeze-universe.json` (< 35 KB) so 24/7 Cloud Cron has accurate multi-venue coverage.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import time
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-PublicUniverseCollector/1.0)"
HTTP_TIMEOUT_SEC = 10
FEED_URL = "https://raw.githubusercontent.com/KhangNgo81/goat-kronos-feed/feed/data/squeeze-universe.json"

EXCLUDED_SYMS = {
    "BTC", "ETH", "USDT", "USDC", "FDUSD", "TUSD", "USDE", "DAI", "BUSD", "USDP",
    "PAXG", "XAU", "XAG", "XAUT", "GOLD", "SILVER", "CL", "WTI", "BRENT", "OIL", "USO",
    "WBTC", "STETH", "WBETH", "CBETH", "RETH",
    "ANT", "ANTHROPIC", "OPENAI", "SPACEX", "STRIPE", "SKHY", "SAMSUNG", "TSM", "TSMC",
    "ASML", "ARM", "AVGO", "MU", "SNDK", "CRWV", "NVDA", "MSTR", "SOXL", "KORU",
    "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOG", "GOOGL", "SPY", "QQQ", "COIN",
    "HOOD", "PLTR", "AMD", "NFLX", "INTC", "BABA", "GME", "AMC",
    "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "DXY", "SPX500", "NAS100", "US100", "US500", "US30",
}

SYM_RE = re.compile(r"^[A-Z0-9]{2,12}$")


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        n = float(val)
        return n if math.isfinite(n) else default
    except Exception:  # noqa: BLE001
        return default


def strip_mult(raw: str) -> str:
    s = raw.strip().lstrip("$")
    if s.startswith("k") and len(s) >= 3 and s[1:].isupper():
        return s[1:]
    up = s.upper()
    for pfx in ("1000000", "100000", "10000", "1000", "1M"):
        if up.startswith(pfx) and len(up) > len(pfx) + 1:
            return up[len(pfx):]
    return up


def fetch_json(url: str, method: str = "GET", body: Any = None, timeout: int = HTTP_TIMEOUT_SEC) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            if attempt == 0:
                time.sleep(0.35)
            else:
                print(f"[universe] warn fetch failed {url}: {exc}")
    return None


def collect_universe() -> dict[str, Any]:
    now_ms = int(time.time() * 1000)

    bybit_raw = fetch_json("https://api.bytick.com/v5/market/tickers?category=linear")
    gate_contracts = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/contracts")
    gate_tickers = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/tickers")
    bitget_raw = fetch_json("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES")
    hl_raw = fetch_json("https://api.hyperliquid.xyz/info", method="POST", body={"type": "metaAndAssetCtxs"})
    okx_oi = fetch_json("https://www.okx.com/api/v5/public/open-interest?instType=SWAP")
    okx_tk = fetch_json("https://www.okx.com/api/v5/market/tickers?instType=SWAP")
    cp_raw = fetch_json("https://api.coinpaprika.com/v1/tickers?quotes=USD", timeout=12)

    mcap_map: dict[str, dict[str, float]] = {}
    if isinstance(cp_raw, list):
        for r in cp_raw:
            sym = str(r.get("symbol", "")).strip().upper()
            usd = (r.get("quotes") or {}).get("USD") or {}
            mc = safe_float(usd.get("market_cap"))
            px = safe_float(usd.get("price"))
            sup = safe_float(r.get("circulating_supply"))
            if not sym or mc <= 0:
                continue
            prev = mcap_map.get(sym)
            if prev is None or mc > prev["mc"]:
                if sup <= 0 and px > 0:
                    sup = mc / px
                mcap_map[sym] = {"mc": mc, "px": px, "sup": sup}

    # Aggregate raw perpetual fields per base symbol
    agg: dict[str, dict[str, Any]] = {}

    def add_venue(
        venue: str,
        raw_sym: str,
        px: float,
        oi_usd: float,
        vol_usd: float,
        fr8_pct: float | None,
        interval_h: float,
        chg24h: float | None = None,
        basis_pct: float | None = None,
    ) -> None:
        sym = strip_mult(raw_sym)
        if not sym or sym in EXCLUDED_SYMS or not SYM_RE.match(sym) or px <= 0:
            return
        entry = agg.get(sym)
        if entry is None:
            entry = {
                "symbol": sym,
                "venues": set(),
                "oiUsd": 0.0,
                "vol24hUsd": 0.0,
                "priceNum": 0.0,
                "priceDen": 0.0,
                "frNum": 0.0,
                "frDen": 0.0,
                "minIntervalH": interval_h,
                "chg24h": chg24h if chg24h is not None else 0.0,
                "basisPct": basis_pct if basis_pct is not None else 0.0,
                "hasGate": False,
                "fallbackPrice": px,
            }
            agg[sym] = entry
        entry["venues"].add(venue)
        entry["oiUsd"] += max(0.0, oi_usd)
        entry["vol24hUsd"] += max(0.0, vol_usd)
        w = max(1.0, vol_usd, oi_usd)
        entry["priceNum"] += px * w
        entry["priceDen"] += w
        if fr8_pct is not None and math.isfinite(fr8_pct):
            fw = max(1.0, oi_usd)
            entry["frNum"] += fr8_pct * fw
            entry["frDen"] += fw
            if interval_h > 0:
                entry["minIntervalH"] = min(entry["minIntervalH"], interval_h)
        if venue == "Gate":
            entry["hasGate"] = True
            if chg24h is not None:
                entry["chg24h"] = chg24h
            if basis_pct is not None:
                entry["basisPct"] = basis_pct
        elif not entry["hasGate"] and chg24h is not None and entry["chg24h"] == 0.0:
            entry["chg24h"] = chg24h

    # 1. Bybit linear
    bybit_list = ((bybit_raw or {}).get("result") or {}).get("list") if isinstance(bybit_raw, dict) else None
    if isinstance(bybit_list, list):
        for r in bybit_list:
            s = str(r.get("symbol", ""))
            if not s.endswith("USDT"):
                continue
            px = safe_float(r.get("lastPrice"))
            oi_val = safe_float(r.get("openInterestValue"))
            if oi_val <= 0:
                oi_val = safe_float(r.get("openInterest")) * px
            vol = safe_float(r.get("turnover24h"))
            fr_raw = r.get("fundingRate")
            ih = safe_float(r.get("fundingIntervalHour"), 8.0) or 8.0
            fr8 = (safe_float(fr_raw) * 100.0 * (8.0 / ih)) if fr_raw not in (None, "") else None
            chg = safe_float(r.get("price24hPcnt")) * 100.0 if r.get("price24hPcnt") not in (None, "") else None
            mark = safe_float(r.get("markPrice"), px)
            idx = safe_float(r.get("indexPrice"), mark)
            basis = ((mark - idx) / idx * 100.0) if idx > 0 else None
            add_venue("Bybit", s[:-4], px, oi_val, vol, fr8, ih, chg, basis)

    # 2. Gate.io
    gate_tk_map: dict[str, dict[str, Any]] = {}
    if isinstance(gate_tickers, list):
        for t in gate_tickers:
            c = str(t.get("contract", ""))
            if c.endswith("_USDT"):
                gate_tk_map[c[:-5].upper()] = t
    if isinstance(gate_contracts, list):
        for c in gate_contracts:
            name = str(c.get("name", ""))
            if not name.endswith("_USDT"):
                continue
            raw_sym = name[:-5].upper()
            t = gate_tk_map.get(raw_sym, {})
            px = safe_float(t.get("last") or c.get("mark_price"))
            mark = safe_float(c.get("mark_price"), px)
            idx = safe_float(c.get("index_price"), mark)
            oi_usd = safe_float(c.get("position_size")) * (safe_float(c.get("quanto_multiplier"), 1.0) or 1.0) * mark
            vol = safe_float(t.get("volume_24h_quote") or t.get("volume_24h_settle"))
            sec = safe_float(c.get("funding_interval"), 28800.0)
            ih = (sec / 3600.0) if sec > 0 else 8.0
            fr_raw = c.get("funding_rate")
            fr8 = (safe_float(fr_raw) * 100.0 * (8.0 / ih)) if fr_raw not in (None, "") else None
            chg = safe_float(t.get("change_percentage")) if t.get("change_percentage") not in (None, "") else None
            basis = ((mark - idx) / idx * 100.0) if idx > 0 else None
            add_venue("Gate", raw_sym, px, oi_usd, vol, fr8, ih, chg, basis)

    # 3. Bitget
    bg_data = bitget_raw.get("data") if isinstance(bitget_raw, dict) else None
    if isinstance(bg_data, list):
        for r in bg_data:
            s = str(r.get("symbol", ""))
            if not s.endswith("USDT"):
                continue
            px = safe_float(r.get("lastPr"))
            oi_usd = safe_float(r.get("holdingAmount")) * px
            vol = safe_float(r.get("usdtVolume"))
            ih = safe_float(r.get("fundingRateInterval"), 8.0) or 8.0
            fr_raw = r.get("fundingRate")
            fr8 = (safe_float(fr_raw) * 100.0 * (8.0 / ih)) if fr_raw not in (None, "") else None
            chg = safe_float(r.get("change24h")) * 100.0 if r.get("change24h") not in (None, "") else None
            add_venue("Bitget", s[:-4], px, oi_usd, vol, fr8, ih, chg, None)

    # 4. Hyperliquid (1h funding)
    if isinstance(hl_raw, list) and len(hl_raw) >= 2:
        univ = (hl_raw[0] or {}).get("universe", []) if isinstance(hl_raw[0], dict) else []
        ctxs = hl_raw[1] if isinstance(hl_raw[1], list) else []
        for u, ctx in zip(univ, ctxs):
            px = safe_float(ctx.get("markPx"))
            oi_usd = safe_float(ctx.get("openInterest")) * px
            vol = safe_float(ctx.get("dayNtlVlm"))
            fr_raw = ctx.get("funding")
            fr8 = (safe_float(fr_raw) * 100.0 * 8.0) if fr_raw not in (None, "") else None
            add_venue("Hyperliquid", str(u.get("name", "")), px, oi_usd, vol, fr8, 1.0, None, None)

    # 5. OKX SWAP
    okx_oi_map: dict[str, float] = {}
    okx_oi_rows = okx_oi.get("data") if isinstance(okx_oi, dict) else None
    if isinstance(okx_oi_rows, list):
        for r in okx_oi_rows:
            inst = str(r.get("instId", ""))
            if inst.endswith("-USDT-SWAP"):
                okx_oi_map[strip_mult(inst[:-10])] = safe_float(r.get("oiUsd"))
    okx_tk_rows = okx_tk.get("data") if isinstance(okx_tk, dict) else None
    if isinstance(okx_tk_rows, list):
        for r in okx_tk_rows:
            inst = str(r.get("instId", ""))
            if not inst.endswith("-USDT-SWAP"):
                continue
            sym = strip_mult(inst[:-10])
            px = safe_float(r.get("last"))
            vol = safe_float(r.get("volCcy24h")) * px
            open24 = safe_float(r.get("open24h"))
            chg = ((px - open24) / open24 * 100.0) if open24 > 0 else None
            add_venue("OKX", sym, px, okx_oi_map.get(sym, 0.0), vol, None, 8.0, chg, None)

    rows: list[dict[str, Any]] = []
    supply_candidates: list[tuple[float, str, int, float]] = []
    active_venues: set[str] = set()
    for sym, e in agg.items():
        mc_info = mcap_map.get(sym)
        if not mc_info or mc_info["mc"] < 2_000_000:
            continue
        if e["oiUsd"] < 1_500_000 or e["vol24hUsd"] < 3_000_000:
            continue
        px = (e["priceNum"] / e["priceDen"]) if e["priceDen"] > 0 else e["fallbackPrice"]
        if mc_info["px"] > 0 and (px / mc_info["px"] > 5.0 or px / mc_info["px"] < 0.2):
            continue
        sup = mc_info["sup"]
        supply_candidates.append((e["oiUsd"], sym, int(round(mc_info["mc"])), round(sup, 2)))
        if e["oiUsd"] < 2_000_000 or e["vol24hUsd"] < 5_000_000:
            continue
        oi_coins = (e["oiUsd"] / px) if px > 0 else 0.0
        oi_mc = (oi_coins / sup) if sup > 0 else (e["oiUsd"] / mc_info["mc"])
        if oi_mc < 0.08 or oi_mc > 15.0:
            continue
        fr8 = (e["frNum"] / e["frDen"]) if e["frDen"] > 0 else 0.0
        for v in e["venues"]:
            active_venues.add(v)
        rows.append({
            "symbol": sym,
            "price": round(px, 8 if px < 0.01 else 5),
            "chg24hPct": round(e["chg24h"], 2),
            "vol24hUsd": int(round(e["vol24hUsd"])),
            "oiUsd": int(round(e["oiUsd"])),
            "oiCoins": round(oi_coins, 2),
            "mcUsd": int(round(mc_info["mc"])),
            "circulatingSupply": round(sup, 2),
            "oiMcInvariant": round(oi_mc, 3),
            "funding8hEqPct": round(fr8, 4),
            "fundingIntervalHours": round(e["minIntervalH"], 2),
            "basisPct": round(e["basisPct"], 4),
            "venueCount": len(e["venues"]),
            "hasGate": bool(e["hasGate"]),
        })

    # Balance LONG-bias (funding <= 0) and SHORT-bias (funding > 0) candidates so Cloud never skews 1-sided
    long_rows = sorted(
        [r for r in rows if r["funding8hEqPct"] <= 0],
        key=lambda x: (x["oiMcInvariant"], x["vol24hUsd"]),
        reverse=True,
    )[:30]
    short_rows = sorted(
        [r for r in rows if r["funding8hEqPct"] > 0],
        key=lambda x: (x["oiMcInvariant"], x["vol24hUsd"]),
        reverse=True,
    )[:30]
    seen_syms: set[str] = set()
    balanced_rows: list[dict[str, Any]] = []
    for r in long_rows + short_rows:
        if r["symbol"] in seen_syms:
            continue
        seen_syms.add(r["symbol"])
        balanced_rows.append(r)
    balanced_rows.sort(key=lambda x: (x["oiMcInvariant"], x["vol24hUsd"]), reverse=True)

    supply_candidates.sort(key=lambda x: x[0], reverse=True)
    supply_table: dict[str, list[float]] = {
        sym: [mc, sup] for _, sym, mc, sup in supply_candidates[:200]
    }

    return {
        "schemaVersion": 2,
        "updatedAt": now_ms,
        "source": "5venue-public",
        "venueCount": len(active_venues),
        "venues": sorted(active_venues),
        "symbols": balanced_rows[:60],
        "supplyTable": supply_table,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.out_dir / "squeeze-universe.json"

    payload = collect_universe()
    if len(payload["symbols"]) < 5:
        prev = fetch_json(FEED_URL, timeout=6)
        if isinstance(prev, dict) and isinstance(prev.get("symbols"), list) and prev["symbols"]:
            out_path.write_text(json.dumps(prev, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            print("[universe] insufficient live data; preserved previous squeeze-universe.json")
            return
    out_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[universe] wrote {len(payload['symbols'])} symbols across {payload['venueCount']} venues -> {out_path}")


if __name__ == "__main__":
    main()
