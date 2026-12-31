#!/usr/bin/env python3
"""
GOAT Crypto Hub — CEX-2 Derivatives & US Institutional Flow V2 Collector ($0/month)
Runs on GitHub Actions every 20m, strictly ZERO fapi.binance.com / zero private botHints.
Outputs:
  - derivatives-flow.json (< 150 KB public snapshot)
  - derivatives-history.json (rolling 30D history for Z-Scores & Funding Velocity)
"""

from __future__ import annotations

import argparse
import json
import math
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-DerivativesFlowCollector/2.0)"
HTTP_TIMEOUT_SEC = 10
FEED_BASE_URL = "https://raw.githubusercontent.com/KhangNgo81/goat-kronos-feed/feed/data"

TOP_SYMBOLS = [
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "SUI", "HYPE", "LINK", "AVAX",
    "ADA", "ARB", "OP", "NEAR", "TAO", "AAVE", "UNI", "PEPE", "WIF", "ENA",
]
MAGNET_SYMBOLS = ("BTC", "ETH", "SOL")

DRY_POWDER_SYMS = {"USDT", "USDC", "FDUSD", "PYUSD"}
YIELD_SYNTH_SYMS = {"USDE", "SUSDE", "USDY", "BUIDL", "USD0", "USDS", "SUSDS", "OUSG"}
HLP_VAULT_ADDRESS = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"

LIQ_TIERS = [
    (100.0, 0.004, 0.14),
    (50.0, 0.005, 0.27),
    (25.0, 0.006, 0.30),
    (10.0, 0.010, 0.19),
    (5.0, 0.015, 0.10),
]


def fetch_json(url: str, method: str = "GET", body: Any = None, timeout: int = HTTP_TIMEOUT_SEC) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            if attempt == 0:
                time.sleep(0.35)
            else:
                print(f"[warn] fetch failed {url}: {exc}")
    return None


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        n = float(val)
        return n if math.isfinite(n) else default
    except Exception:  # noqa: BLE001
        return default


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def normalize_sym(raw: str) -> str:
    s = raw.strip().lstrip("$")
    if s.startswith("k") and len(s) >= 3 and s[1:].isupper():
        return s[1:]
    up = s.upper()
    for pfx in ("1000000", "100000", "10000", "1000", "1M"):
        if up.startswith(pfx) and len(up) > len(pfx) + 1:
            return up[len(pfx):]
    return up


def norm_funding_8h_apr(rate_period_pct: float | None, interval_h: float = 8.0) -> tuple[float | None, float | None]:
    if rate_period_pct is None or not math.isfinite(rate_period_pct):
        return None, None
    hrs = interval_h if interval_h > 0 and math.isfinite(interval_h) else 8.0
    return round(rate_period_pct * (8.0 / hrs), 4), round(rate_period_pct * (24.0 / hrs) * 365.0, 2)


def z_score(current: float, history: list[float]) -> float | None:
    clean = [x for x in history if isinstance(x, (int, float)) and math.isfinite(x)]
    if len(clean) < 7 or not math.isfinite(current):
        return None
    mean = sum(clean) / len(clean)
    var = sum((x - mean) ** 2 for x in clean) / len(clean)
    std = math.sqrt(var)
    if std < 1e-9:
        return None
    return round(clamp((current - mean) / std, -5.0, 5.0), 2)


def fmt_ddmm(ts_ms: float) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return f"{dt.day:02d}/{dt.month:02d}"


def load_json_if_exists(path: Path) -> dict[str, Any] | None:
    if path.exists():
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
        except Exception:  # noqa: BLE001
            return None
    return None


def load_previous_state(out_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    flow_prev = load_json_if_exists(out_dir / "derivatives-flow.json")
    hist_prev = load_json_if_exists(out_dir / "derivatives-history.json")
    if flow_prev is None:
        remote_flow = fetch_json(f"{FEED_BASE_URL}/derivatives-flow.json", timeout=6)
        if isinstance(remote_flow, dict):
            flow_prev = remote_flow
    if hist_prev is None:
        remote_hist = fetch_json(f"{FEED_BASE_URL}/derivatives-history.json", timeout=6)
        if isinstance(remote_hist, dict):
            hist_prev = remote_hist
    return flow_prev or {}, hist_prev or {}


def fetch_bn_vision_klines(symbol: str, interval: str, limit: int) -> list[dict[str, float]]:
    raw = fetch_json(
        f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval}&limit={min(limit, 500)}"
    )
    if not isinstance(raw, list):
        return []
    out: list[dict[str, float]] = []
    for r in raw:
        try:
            ts_ms = float(r[0])
            out.append({
                "ts_sec": int(ts_ms // 1000),
                "ts_ms": ts_ms,
                "o": safe_float(r[1]),
                "h": safe_float(r[2]),
                "l": safe_float(r[3]),
                "c": safe_float(r[4]),
                "v": safe_float(r[7]) or safe_float(r[5]),
            })
        except Exception:  # noqa: BLE001
            continue
    return out


def fetch_core5_perps() -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Fetches US/CF-safe Core-5 venues: OKX, Gate, Bitget, Hyperliquid, Deribit."""
    gate_tickers = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/tickers")
    gate_contracts = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/contracts")
    bitget_raw = fetch_json("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES")
    hl_raw = fetch_json("https://api.hyperliquid.xyz/info", method="POST", body={"type": "metaAndAssetCtxs"})
    okx_raw = fetch_json("https://www.okx.com/api/v5/market/tickers?instType=SWAP")
    deribit_btc = fetch_json("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=BTC&kind=future")
    deribit_eth = fetch_json("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=ETH&kind=future")

    gate_intervals: dict[str, float] = {}
    if isinstance(gate_contracts, list):
        for c in gate_contracts:
            name = str(c.get("name", ""))
            if name.endswith("_USDT"):
                sec = safe_float(c.get("funding_interval"), 28800.0)
                gate_intervals[normalize_sym(name[:-5])] = sec / 3600.0 if sec > 0 else 8.0

    by_sym: dict[str, list[dict[str, Any]]] = {}
    active_venues: set[str] = set()

    def push(entry: dict[str, Any]) -> None:
        sym = entry["symbol"]
        if sym not in TOP_SYMBOLS or entry["price"] <= 0:
            return
        by_sym.setdefault(sym, []).append(entry)
        active_venues.add(entry["exchange"])

    if isinstance(gate_tickers, list):
        for r in gate_tickers:
            contract = str(r.get("contract", ""))
            if not contract.endswith("_USDT"):
                continue
            sym = normalize_sym(contract[:-5])
            px = safe_float(r.get("last"))
            v24 = safe_float(r.get("volume_24h"))
            v_base = safe_float(r.get("volume_24h_base"))
            quanto = v_base / v24 if v24 > 0 and v_base > 0 else 0.0
            oi_usd = safe_float(r.get("total_size")) * quanto * px if quanto > 0 else 0.0
            interval_h = gate_intervals.get(sym, 8.0)
            fr_raw = r.get("funding_rate")
            fr_pct = safe_float(fr_raw) * 100.0 if fr_raw not in (None, "") else None
            fr8, apr = norm_funding_8h_apr(fr_pct, interval_h)
            push({
                "exchange": "Gate", "symbol": sym, "price": px,
                "oiUsd": oi_usd, "oiCoins": (oi_usd / px) if px > 0 else 0.0,
                "vol24hUsd": safe_float(r.get("volume_24h_settle")),
                "funding8hEqPct": fr8, "fundingAprPct": apr, "fundingIntervalHours": interval_h,
            })

    bg_data = bitget_raw.get("data") if isinstance(bitget_raw, dict) else None
    if isinstance(bg_data, list):
        for r in bg_data:
            s = str(r.get("symbol", ""))
            if not s.endswith("USDT"):
                continue
            sym = normalize_sym(s[:-4])
            px = safe_float(r.get("lastPr"))
            oi_coins = safe_float(r.get("holdingAmount"))
            interval_h = safe_float(r.get("fundingRateInterval"), 8.0) or 8.0
            fr_raw = r.get("fundingRate")
            fr_pct = safe_float(fr_raw) * 100.0 if fr_raw not in (None, "") else None
            fr8, apr = norm_funding_8h_apr(fr_pct, interval_h)
            push({
                "exchange": "Bitget", "symbol": sym, "price": px,
                "oiUsd": oi_coins * px, "oiCoins": oi_coins,
                "vol24hUsd": safe_float(r.get("usdtVolume")),
                "funding8hEqPct": fr8, "fundingAprPct": apr, "fundingIntervalHours": interval_h,
            })

    if isinstance(hl_raw, list) and len(hl_raw) >= 2:
        univ = hl_raw[0].get("universe", []) if isinstance(hl_raw[0], dict) else []
        ctxs = hl_raw[1] if isinstance(hl_raw[1], list) else []
        for u, ctx in zip(univ, ctxs):
            sym = normalize_sym(str(u.get("name", "")))
            px = safe_float(ctx.get("markPx"))
            oi_coins = safe_float(ctx.get("openInterest"))
            fr_raw = ctx.get("funding")
            fr_pct = safe_float(fr_raw) * 100.0 if fr_raw not in (None, "") else None
            fr8, apr = norm_funding_8h_apr(fr_pct, 1.0)
            push({
                "exchange": "Hyperliquid", "symbol": sym, "price": px,
                "oiUsd": oi_coins * px, "oiCoins": oi_coins,
                "vol24hUsd": safe_float(ctx.get("dayNtlVlm")),
                "funding8hEqPct": fr8, "fundingAprPct": apr, "fundingIntervalHours": 1.0,
            })

    okx_data = okx_raw.get("data") if isinstance(okx_raw, dict) else None
    if isinstance(okx_data, list):
        for r in okx_data:
            inst = str(r.get("instId", ""))
            if not inst.endswith("-USDT-SWAP"):
                continue
            sym = normalize_sym(inst[:-10])
            px = safe_float(r.get("last"))
            push({
                "exchange": "OKX", "symbol": sym, "price": px,
                "oiUsd": 0.0, "oiCoins": 0.0,
                "vol24hUsd": safe_float(r.get("volCcy24h")) * px,
                "funding8hEqPct": None, "fundingAprPct": None, "fundingIntervalHours": 8.0,
            })

    for sym_key, dr_raw in (("BTC", deribit_btc), ("ETH", deribit_eth)):
        rows = dr_raw.get("result") if isinstance(dr_raw, dict) else None
        if not isinstance(rows, list):
            continue
        target_name = f"{sym_key}-PERPETUAL"
        for r in rows:
            if r.get("instrument_name") != target_name:
                continue
            px = safe_float(r.get("mark_price"))
            oi_usd = safe_float(r.get("open_interest"))
            fr_raw = r.get("funding_8h")
            fr_pct = safe_float(fr_raw) * 100.0 if isinstance(fr_raw, (int, float)) else None
            fr8, apr = norm_funding_8h_apr(fr_pct, 8.0)
            push({
                "exchange": "Deribit", "symbol": sym_key, "price": px,
                "oiUsd": oi_usd, "oiCoins": (oi_usd / px) if px > 0 else 0.0,
                "vol24hUsd": safe_float(r.get("volume_usd")),
                "funding8hEqPct": fr8, "fundingAprPct": apr, "fundingIntervalHours": 8.0,
            })

    return by_sym, len(active_venues)


def build_1d_magnets(candles: list[dict[str, float]], total_oi_usd: float, cur_px: float) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int]:
    """Python parity of shared/derivatives-flow-math.ts buildOiDeltaLiquidationGrid (1D magnets)."""
    cols = len(candles)
    if cols < 6 or cur_px <= 0 or total_oi_usd <= 0:
        return None, None, 0
    rows = 68
    raw_min = min(c["l"] for c in candles)
    raw_max = max(c["h"] for c in candles)
    span = max(raw_max - raw_min, raw_max * 0.04)
    min_p = max(raw_min * 0.88, raw_min - span * 0.26)
    max_p = raw_max + span * 0.26
    step = (max_p - min_p) / rows
    avg_vol = sum(max(c["v"], 1.0) for c in candles) / cols
    base_energy = (max(100_000.0, total_oi_usd) * 0.065) / cols
    step_decay = 0.5 ** (1.0 / max(12.0, cols * 0.45))

    bands: list[dict[str, Any]] = []
    for c in candles:
        for b in bands:
            b["usd"] *= step_decay
            hit = c["h"] >= b["price"] if b["side"] == "SHORT" else c["l"] <= b["price"]
            if hit:
                b["sweeps"] += 1
                b["usd"] = b["usd"] * 0.2 if b["sweeps"] == 1 else 0.0
        bands = [b for b in bands if b["usd"] >= 1.0]

        mid = (c["h"] + c["l"] + c["c"]) / 3.0
        energy = base_energy * clamp((c["v"] or avg_vol) / avg_vol, 0.35, 2.6)
        for lev, maint, w in LIQ_TIERS:
            s_px = mid * (1.0 + 1.0 / lev - maint)
            if min_p <= s_px <= max_p:
                r = int(clamp((s_px - min_p) / step, 0, rows - 1))
                bands.append({"row": r, "side": "SHORT", "price": s_px, "usd": energy * w, "sweeps": 0})
            l_px = mid * (1.0 - 1.0 / lev + maint)
            if min_p <= l_px <= max_p:
                r = int(clamp((l_px - min_p) / step, 0, rows - 1))
                bands.append({"row": r, "side": "LONG", "price": l_px, "usd": energy * w * 1.04, "sweeps": 0})

    row_usd = [0.0] * rows
    for b in bands:
        row_usd[b["row"]] += b["usd"]

    short_cands, long_cands = [], []
    unswept = 0.0
    for r, usd in enumerate(row_usd):
        if usd <= 0:
            continue
        px = min_p + ((r + 0.5) / rows) * (max_p - min_p)
        dist_pct = round(((px - cur_px) / cur_px) * 100.0, 2)
        if px > cur_px * 1.001:
            unswept += usd
            short_cands.append({
                "price": round(px, 2), "distancePct": dist_pct,
                "estUsd": round(usd), "side": "SHORT",
                "bandPct": 3 if abs(dist_pct) <= 3 else (5 if abs(dist_pct) <= 5 else math.ceil(abs(dist_pct))),
            })
        elif px < cur_px * 0.999:
            unswept += usd
            long_cands.append({
                "price": round(px, 2), "distancePct": dist_pct,
                "estUsd": round(usd), "side": "LONG",
                "bandPct": 3 if abs(dist_pct) <= 3 else (5 if abs(dist_pct) <= 5 else math.ceil(abs(dist_pct))),
            })

    def pick_best(cands: list[dict[str, Any]]) -> dict[str, Any] | None:
        within = [x for x in cands if abs(x["distancePct"]) <= 5.5]
        pool = within if within else cands
        return max(pool, key=lambda x: x["estUsd"]) if pool else None

    return pick_best(short_cands), pick_best(long_cands), round(unswept)


def fetch_coinbase_premium_v2(cb_hist: list[float]) -> dict[str, Any] | None:
    cb_tick = fetch_json("https://api.exchange.coinbase.com/products/BTC-USD/ticker")
    usdt_tick = fetch_json("https://api.exchange.coinbase.com/products/USDT-USD/ticker")
    cb_candles = fetch_json("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=3600")
    usdt_candles = fetch_json("https://api.exchange.coinbase.com/products/USDT-USD/candles?granularity=3600")
    bn_1h = fetch_bn_vision_klines("BTCUSDT", "1h", 175)

    spot_map = {c["ts_sec"]: c["c"] for c in bn_1h if c["c"] > 0}
    usdt_map: dict[int, float] = {}
    if isinstance(usdt_candles, list):
        for r in usdt_candles:
            try:
                rate = safe_float(r[4], 1.0)
                if 0.9 <= rate <= 1.1:
                    usdt_map[int(r[0])] = rate
            except Exception:  # noqa: BLE001
                continue

    live_usdt = safe_float(usdt_tick.get("price") if isinstance(usdt_tick, dict) else None, 1.0)
    if not (0.9 <= live_usdt <= 1.1):
        live_usdt = 1.0

    series: list[dict[str, Any]] = []
    us_vals, other_vals = [], []
    current_hour_sec = (int(datetime.now(timezone.utc).timestamp()) // 3600) * 3600
    if isinstance(cb_candles, list):
        for r in cb_candles[:180]:
            try:
                ts_sec = int(r[0])
                # Skip in-progress current hour candle (Coinbase candles lag behind Binance Vision)
                if ts_sec >= current_hour_sec:
                    continue
                cb_close = safe_float(r[4])
                sp_close = spot_map.get(ts_sec, 0.0)
                if cb_close <= 0 or sp_close <= 0:
                    continue
                u_rate = usdt_map.get(ts_sec, live_usdt)
                denom = sp_close * u_rate
                prem = round(((cb_close - denom) / denom) * 100.0, 4)
                series.append({"ts": ts_sec * 1000, "premiumPct": prem})
                hr = datetime.fromtimestamp(ts_sec, tz=timezone.utc).hour
                if 13 <= hr <= 19:
                    us_vals.append(prem)
                else:
                    other_vals.append(prem)
            except Exception:  # noqa: BLE001
                continue

    series.sort(key=lambda x: x["ts"])
    live_cb = safe_float(cb_tick.get("price") if isinstance(cb_tick, dict) else None, 0.0)
    live_spot = bn_1h[-1]["c"] if bn_1h else 0.0
    if live_cb <= 0 and not series:
        return None

    denom_live = live_spot * live_usdt
    prem_live = round(((live_cb - denom_live) / denom_live) * 100.0, 4) if live_cb > 0 and denom_live > 0 else series[-1]["premiumPct"]
    if live_cb > 0 and denom_live > 0:
        series.append({"ts": current_hour_sec * 1000, "premiumPct": prem_live})
        hr_now = datetime.fromtimestamp(current_hour_sec, tz=timezone.utc).hour
        if 13 <= hr_now <= 19:
            us_vals.append(prem_live)
        else:
            other_vals.append(prem_live)
    sig = "US_BUYING" if prem_live >= 0.02 else ("US_SELLING" if prem_live <= -0.02 else "NEUTRAL")
    z30 = z_score(prem_live, cb_hist + [x["premiumPct"] for x in series])

    return {
        "coinbasePrice": round(live_cb, 2),
        "okxPrice": round(live_spot, 2),
        "premiumPct": prem_live,
        "signal": sig,
        "zScore30d": z30,
        "usSessionAvgPct": round(sum(us_vals) / len(us_vals), 4) if us_vals else None,
        "asiaEuAvgPct": round(sum(other_vals) / len(other_vals), 4) if other_vals else None,
        "usdtUsdRate": round(live_usdt, 5),
        "series24h": series[-24:],
        "series7d": series[-168:],
    }


def fetch_etf_asset(asset: str, btc_metrics: dict[str, Any], prev_asset: dict[str, Any] | None) -> dict[str, Any] | None:
    cat = asset.lower()
    chart_raw = fetch_json(f"https://api.coinmarketcap.com/data-api/v3/etf/overview/netflow/chart?category={cat}&range=30d")
    list_raw = fetch_json(f"https://api.coinmarketcap.com/data-api/v3/etf/list?category={cat}")
    klines_1d = fetch_bn_vision_klines(f"{asset}USDT", "1d", 45)
    date_px = {fmt_ddmm(c["ts_ms"]): c["c"] for c in klines_1d if c["c"] > 0}
    spot_px = klines_1d[-1]["c"] if klines_1d else 0.0

    points = chart_raw.get("data", {}).get("points", []) if isinstance(chart_raw, dict) else []
    non_zero = []
    if isinstance(points, list):
        for p in points:
            ts = safe_float(p.get("timestamp"))
            val = safe_float(p.get("value"))
            if ts > 0 and val != 0:
                non_zero.append((ts, val))
    non_zero.sort(key=lambda x: x[0])

    if not non_zero:
        return prev_asset

    def map_pt(item: tuple[float, float]) -> dict[str, Any]:
        ts, val = item
        dm = fmt_ddmm(ts)
        row: dict[str, Any] = {"date": dm, "valueUsd": round(val)}
        if dm in date_px:
            row["priceUsd"] = round(date_px[dm], 2)
        return row

    days30 = [map_pt(x) for x in non_zero[-30:]]
    days7 = days30[-7:]
    latest_usd = days7[-1]["valueUsd"]
    week_usd = round(sum(d["valueUsd"] for d in days7))
    net_5d = round(sum(d["valueUsd"] for d in days30[-5:]))
    net_20d = round(sum(d["valueUsd"] for d in days30[-20:]))
    green_days = sum(1 for d in days7 if d["valueUsd"] > 0)

    streak = 0
    if days30:
        sign = 1 if days30[-1]["valueUsd"] >= 0 else -1
        for d in reversed(days30):
            if (d["valueUsd"] >= 0 and sign > 0) or (d["valueUsd"] < 0 and sign < 0):
                streak += sign
            else:
                break

    issuance_ratio = None
    if asset == "BTC" and spot_px > 0:
        issuance_ratio = round(latest_usd / (450.0 * spot_px), 2)

    basis_flag = "NEUTRAL"
    if net_5d > 500_000_000 and asset == "BTC":
        fr8 = safe_float(btc_metrics.get("funding8hEqPct"), 0.0)
        oi_delta = safe_float(btc_metrics.get("oiCoinsDelta24hPct"), 0.0)
        if fr8 >= 0.015 and oi_delta >= 1.5:
            basis_flag = "BASIS_ARB_HEAVY"
        else:
            basis_flag = "DIRECTIONAL_DEMAND"
    elif net_5d < -300_000_000:
        basis_flag = "OUTFLOW_PRESSURE"
    elif net_5d > 0:
        basis_flag = "DIRECTIONAL_DEMAND"

    issuers = []
    raw_list = list_raw.get("data") if isinstance(list_raw, dict) else None
    if isinstance(raw_list, list):
        filtered = [x for x in raw_list if x.get("ticker") and safe_float(x.get("aum")) > 0]
        filtered.sort(key=lambda x: safe_float(x.get("aum")), reverse=True)
        for x in filtered[:5]:
            pd_raw = x.get("premiumDiscount")
            issuers.append({
                "ticker": str(x.get("ticker")),
                "name": str(x.get("name") or x.get("ticker")),
                "aumUsd": round(safe_float(x.get("aum"))),
                "volume24hUsd": round(safe_float(x.get("volume"))),
                "premiumDiscountPct": round(safe_float(pd_raw), 2) if pd_raw not in (None, "") else None,
            })

    out: dict[str, Any] = {
        "asset": asset,
        "latestUsd": latest_usd,
        "weekUsd": week_usd,
        "greenDays": green_days,
        "net5dUsd": net_5d,
        "net20dUsd": net_20d,
        "streakDays": streak,
        "issuanceRatio": issuance_ratio,
        "basisArbFlag": basis_flag,
        "days": days7,
        "days30": days30,
    }
    if issuers:
        out["issuers"] = issuers
    return out


def fetch_stablecoins_v2(btc_mcap_usd: float) -> dict[str, Any] | None:
    stables_raw = fetch_json("https://stablecoins.llama.fi/stablecoins?includePrices=false")
    chart_raw = fetch_json("https://stablecoins.llama.fi/stablecoincharts/all")
    if not isinstance(chart_raw, list) or len(chart_raw) < 31:
        return None

    series = []
    for pt in chart_raw:
        ts_ms = safe_float(pt.get("date")) * 1000.0
        tot = safe_float((pt.get("totalCirculatingUSD") or {}).get("peggedUSD"))
        if ts_ms > 0 and tot > 0:
            series.append({"ts": int(ts_ms), "totalUsd": round(tot)})
    series.sort(key=lambda x: x["ts"])
    series90 = series[-90:]
    if len(series90) < 31:
        return None

    latest = series90[-1]["totalUsd"]
    prev7 = series90[max(0, len(series90) - 8)]["totalUsd"]
    prev30 = series90[max(0, len(series90) - 31)]["totalUsd"]

    assets = stables_raw.get("peggedAssets", []) if isinstance(stables_raw, dict) else []
    buckets: dict[str, tuple[float, float, float]] = {}  # sym -> (cur, prev7, prev30)
    for a in assets:
        sym = str(a.get("symbol", "")).upper()
        cur = safe_float((a.get("circulating") or {}).get("peggedUSD"))
        p7 = safe_float((a.get("circulatingPrevWeek") or {}).get("peggedUSD"))
        p30 = safe_float((a.get("circulatingPrevMonth") or {}).get("peggedUSD"))
        if sym and cur > 0:
            buckets[sym] = (cur, p7, p30)

    def get_cur(s: str) -> float:
        return buckets.get(s, (0.0, 0.0, 0.0))[0]

    dp_cur = sum(buckets[s][0] for s in DRY_POWDER_SYMS if s in buckets)
    dp_p7 = sum((buckets[s][1] or buckets[s][0]) for s in DRY_POWDER_SYMS if s in buckets)
    dp_p30 = sum((buckets[s][2] or buckets[s][0]) for s in DRY_POWDER_SYMS if s in buckets)

    usde_cur = get_cur("USDE") + get_cur("SUSDE")
    tbill_cur = sum(get_cur(s) for s in ("USDY", "BUIDL", "USD0", "USDS", "SUSDS", "OUSG"))
    yield_synth_usd = usde_cur + tbill_cur
    denom_tot = dp_cur + yield_synth_usd

    usdt_cur, usdt_p7, _ = buckets.get("USDT", (0.0, 0.0, 0.0))
    usdc_cur, usdc_p7, _ = buckets.get("USDC", (0.0, 0.0, 0.0))

    return {
        "totalSupplyUsd": latest,
        "change7dUsd": latest - prev7,
        "change7dPct": round(((latest - prev7) / prev7) * 100.0, 2) if prev7 > 0 else 0.0,
        "change30dUsd": latest - prev30,
        "change30dPct": round(((latest - prev30) / prev30) * 100.0, 2) if prev30 > 0 else 0.0,
        "usdtUsd": round(usdt_cur),
        "usdtChange7dPct": round(((usdt_cur - usdt_p7) / usdt_p7) * 100.0, 2) if usdt_p7 > 0 else 0.0,
        "usdcUsd": round(usdc_cur),
        "usdcChange7dPct": round(((usdc_cur - usdc_p7) / usdc_p7) * 100.0, 2) if usdc_p7 > 0 else 0.0,
        "dryPowder": {
            "dryPowderUsd": round(dp_cur),
            "dryPowderChange7dPct": round(((dp_cur - dp_p7) / dp_p7) * 100.0, 2) if dp_p7 > 0 else 0.0,
            "dryPowderChange30dPct": round(((dp_cur - dp_p30) / dp_p30) * 100.0, 2) if dp_p30 > 0 else 0.0,
            "yieldSyntheticUsd": round(yield_synth_usd),
            "yieldSyntheticSharePct": round((yield_synth_usd / denom_tot) * 100.0, 2) if denom_tot > 0 else 0.0,
            "ssr": round(btc_mcap_usd / dp_cur, 2) if btc_mcap_usd > 0 and dp_cur > 0 else None,
            "usdtUsd": round(usdt_cur),
            "usdcUsd": round(usdc_cur),
            "fdusdUsd": round(get_cur("FDUSD")),
            "pyusdUsd": round(get_cur("PYUSD")),
            "usdeUsd": round(usde_cur),
            "tbillUsd": round(tbill_cur),
        },
        "series90d": series90,
    }


def fetch_hlp_vault() -> dict[str, Any] | None:
    raw = fetch_json(
        "https://api.hyperliquid.xyz/info",
        method="POST",
        body={"type": "clearinghouseState", "user": HLP_VAULT_ADDRESS},
    )
    if not isinstance(raw, dict):
        return None
    margin = raw.get("marginSummary") or {}
    acct_val = safe_float(margin.get("accountValue"))
    total_ntl = safe_float(margin.get("totalNtlPos"))
    if acct_val <= 0 and total_ntl <= 0:
        return None

    positions = []
    signed_net = 0.0
    for item in raw.get("assetPositions") or []:
        pos = item.get("position") or {}
        coin = str(pos.get("coin", "")).upper()
        szi = safe_float(pos.get("szi"))
        ntl = abs(safe_float(pos.get("positionValue")))
        upnl = safe_float(pos.get("unrealizedPnl"))
        if not coin or ntl <= 0:
            continue
        side = "LONG" if szi >= 0 else "SHORT"
        signed_net += ntl if szi >= 0 else -ntl
        positions.append({"coin": coin, "side": side, "notionalUsd": round(ntl), "unrealizedPnlUsd": round(upnl)})

    positions.sort(key=lambda x: x["notionalUsd"], reverse=True)
    net_side = "LONG" if signed_net > total_ntl * 0.1 else ("SHORT" if signed_net < -total_ntl * 0.1 else "NEUTRAL")
    return {
        "accountValueUsd": round(acct_val),
        "totalNtlPosUsd": round(total_ntl),
        "netSide": net_side,
        "topPositions": positions[:5],
        "updatedAt": int(time.time() * 1000),
    }


def compute_structural_cycle(btc_dom: float | None, eth_btc: float | None, eth_btc_24h: float | None) -> dict[str, Any] | None:
    d_klines = fetch_bn_vision_klines("BTCUSDT", "1d", 220)
    w_klines = fetch_bn_vision_klines("BTCUSDT", "1w", 200)
    if not d_klines:
        return None
    d_closes = [c["c"] for c in reversed(d_klines) if c["c"] > 0]
    w_closes = [c["c"] for c in reversed(w_klines) if c["c"] > 0]
    price = d_closes[0]
    fng_raw = fetch_json("https://api.alternative.me/fng/?limit=1")
    fng = 50
    try:
        fng = int(fng_raw["data"][0]["value"])
    except Exception:  # noqa: BLE001
        pass

    ma200d = sum(d_closes[:min(200, len(d_closes))]) / min(200, len(d_closes)) if len(d_closes) >= 150 else 0.0
    mayer = round(price / ma200d, 2) if ma200d > 0 else None
    ma111d = sum(d_closes[:111]) / 111.0 if len(d_closes) >= 111 else 0.0
    ma350x2 = (sum(w_closes[:50]) / 50.0) * 2.0 if len(w_closes) >= 50 else 0.0
    pi_gap = round(((ma111d - ma350x2) / ma350x2) * 100.0, 1) if ma111d > 0 and ma350x2 > 0 else None
    ma200w = sum(w_closes[:min(200, len(w_closes))]) / min(200, len(w_closes)) if len(w_closes) >= 100 else 0.0
    dist_200w = round(((price - ma200w) / ma200w) * 100.0, 1) if ma200w > 0 else None

    mayer_s = clamp(((mayer - 0.65) / (2.4 - 0.65)) * 100.0, 0.0, 100.0) if mayer is not None else 50.0
    pi_s = clamp(((pi_gap + 45.0) / 45.0) * 100.0, 0.0, 100.0) if pi_gap is not None else 50.0
    w200_s = clamp((dist_200w / 240.0) * 100.0, 0.0, 100.0) if dist_200w is not None else 50.0
    score = round(mayer_s * 0.35 + pi_s * 0.25 + w200_s * 0.15 + clamp(fng, 0, 100) * 0.15 + 50.0 * 0.10)
    zone = "ACCUMULATION" if score <= 35 else ("OVERHEATED" if score > 68 else "MID_CYCLE")
    return {
        "score": int(clamp(score, 0, 100)),
        "zone": zone,
        "price": round(price, 2),
        "mayerMultiple": mayer,
        "piCycleGapPct": pi_gap,
        "dist200wPct": dist_200w,
        "fearGreedValue": fng,
        "altcoinSeasonIndex": 50,
        "btcDominancePct": round(btc_dom, 2) if btc_dom else None,
        "ethBtcRatio": round(eth_btc, 5) if eth_btc else None,
        "ethBtcChange24hPct": round(eth_btc_24h, 2) if eth_btc_24h is not None else None,
        "asOf": int(time.time() * 1000),
    }


def compute_tactical_flow(
    funding_z: float | None,
    oi_z: float | None,
    etf_5d: float | None,
    cb_prem: float | None,
    dp_30d: float | None,
    ssr: float | None,
    btc_dom: float | None,
    eth_btc_24h: float | None,
    now_ms: int,
) -> dict[str, Any]:
    f_s = round(clamp(((funding_z + 2.0) / 4.0) * 20.0, 0.0, 20.0)) if funding_z is not None else 10
    o_s = round(clamp(((oi_z + 2.0) / 4.0) * 20.0, 0.0, 20.0)) if oi_z is not None else 10
    e_n = clamp(((etf_5d / 1_000_000_000.0) + 1.0) / 2.0, 0.0, 1.0) if etf_5d is not None else 0.5
    c_n = clamp((cb_prem + 0.12) / 0.24, 0.0, 1.0) if cb_prem is not None else 0.5
    u_s = round((e_n * 0.6 + c_n * 0.4) * 20.0)
    dp_n = clamp((dp_30d + 4.0) / 10.0, 0.0, 1.0) if dp_30d is not None else 0.5
    ss_n = clamp((22.0 - ssr) / 16.0, 0.0, 1.0) if ssr is not None else 0.5
    d_s = round((dp_n * 0.65 + ss_n * 0.35) * 20.0)
    dom_n = clamp((65.0 - btc_dom) / 25.0, 0.0, 1.0) if btc_dom is not None else 0.5
    eb_n = clamp((eth_btc_24h + 4.0) / 8.0, 0.0, 1.0) if eth_btc_24h is not None else 0.5
    r_s = round((dom_n * 0.55 + eb_n * 0.45) * 20.0)

    pillars = [
        {"id": "funding_z", "labelEn": "OI-Weighted Funding Z", "labelVi": "Funding Z-Score (30D)", "score20": f_s,
         "valueText": f"{funding_z:+.2f}σ" if funding_z is not None else "—", "asOf": now_ms},
        {"id": "oi_heat", "labelEn": "OI-Coin Leverage Heat", "labelVi": "Nhiệt đòn bẩy OI-Coin", "score20": o_s,
         "valueText": f"{oi_z:+.2f}σ" if oi_z is not None else "—", "asOf": now_ms},
        {"id": "us_flow", "labelEn": "US ETF & CB Premium", "labelVi": "ETF Mỹ & CB Premium", "score20": u_s,
         "valueText": f"{cb_prem:+.3f}%" if cb_prem is not None else "—", "asOf": now_ms},
        {"id": "dry_powder", "labelEn": "Dry Powder 30D & SSR", "labelVi": "Dry Powder 30D & SSR", "score20": d_s,
         "valueText": f"{dp_30d:+.2f}%" + (f" · SSR {ssr:.1f}" if ssr is not None else "") if dp_30d is not None else "—", "asOf": now_ms},
        {"id": "rotation", "labelEn": "BTC.D / ETH-BTC Rotation", "labelVi": "Luân chuyển BTC.D / ETH-BTC", "score20": r_s,
         "valueText": f"BTC.D {btc_dom:.1f}%" if btc_dom is not None else "—", "asOf": now_ms},
    ]
    total = int(clamp(sum(p["score20"] for p in pillars), 0, 100))
    zone = "COOL" if total <= 35 else ("OVERHEATED" if total > 68 else "NEUTRAL")
    return {"score": total, "zone": zone, "pillars": pillars, "updatedAt": now_ms}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    now_ms = int(time.time() * 1000)

    flow_prev, hist_prev = load_previous_state(out_dir)

    # 1. Core-5 Perp Bulk + CoinPaprika/Binance Vision spot data
    perps_by_sym, venue_count = fetch_core5_perps()
    global_pap = fetch_json("https://api.coinpaprika.com/v1/global")
    btc_dom = safe_float(global_pap.get("bitcoin_dominance_percentage")) if isinstance(global_pap, dict) else None
    total_mcap = safe_float(global_pap.get("market_cap_usd")) if isinstance(global_pap, dict) else 0.0
    btc_mcap = total_mcap * (btc_dom / 100.0) if total_mcap > 0 and btc_dom else 0.0

    pap_tickers = fetch_json("https://api.coinpaprika.com/v1/tickers?limit=500")
    mcap_map: dict[str, float] = {}
    if isinstance(pap_tickers, list):
        for r in pap_tickers:
            sym = str(r.get("symbol", "")).upper()
            mc = safe_float(((r.get("quotes") or {}).get("USD") or {}).get("market_cap"))
            if sym and mc > 0 and sym not in mcap_map:
                mcap_map[sym] = mc

    bn_spot_24h = fetch_json("https://data-api.binance.vision/api/v3/ticker/24hr")
    spot_vol_map: dict[str, float] = {}
    eth_btc, eth_btc_24h = None, None
    if isinstance(bn_spot_24h, list):
        for r in bn_spot_24h:
            s = str(r.get("symbol", ""))
            if s == "ETHBTC":
                eth_btc = safe_float(r.get("lastPrice")) or None
                eth_btc_24h = safe_float(r.get("priceChangePercent"))
            elif s.endswith("USDT"):
                spot_vol_map[s[:-4].upper()] = safe_float(r.get("quoteVolume"))

    # 2. Rolling history updates (keep max 720 hourly slots ~ 30D)
    sym_hist_in = hist_prev.get("symbols") if isinstance(hist_prev.get("symbols"), dict) else {}
    cb_hist_in = hist_prev.get("cbPremium") if isinstance(hist_prev.get("cbPremium"), list) else []
    new_sym_hist: dict[str, list[dict[str, float]]] = {}
    deriv_symbols: dict[str, dict[str, Any]] = {}

    for sym in TOP_SYMBOLS:
        rows = perps_by_sym.get(sym, [])
        if not rows:
            continue
        tot_oi_usd = sum(r["oiUsd"] for r in rows)
        tot_oi_coins = sum(r["oiCoins"] for r in rows)
        tot_perp_vol = sum(r["vol24hUsd"] for r in rows)
        px = next((r["price"] for r in rows if r["price"] > 0), 0.0)

        w_num = sum(r["funding8hEqPct"] * r["oiUsd"] for r in rows if r["funding8hEqPct"] is not None and r["oiUsd"] > 0)
        w_den = sum(r["oiUsd"] for r in rows if r["funding8hEqPct"] is not None and r["oiUsd"] > 0)
        eq_rates = [r["funding8hEqPct"] for r in rows if r["funding8hEqPct"] is not None]
        fr8 = round(w_num / w_den, 4) if w_den > 0 else (round(sum(eq_rates) / len(eq_rates), 4) if eq_rates else None)
        _, apr = norm_funding_8h_apr(fr8, 8.0)

        h_rows = sym_hist_in.get(sym) if isinstance(sym_hist_in.get(sym), list) else []
        cutoff_30d = now_ms - 30 * 86_400_000
        h_clean = [x for x in h_rows if isinstance(x, dict) and safe_float(x.get("ts")) >= cutoff_30d]
        last_ts = safe_float(h_clean[-1].get("ts")) if h_clean else 0.0
        if now_ms - last_ts >= 45 * 60_000:  # append ~hourly
            h_clean.append({"ts": now_ms, "oiCoins": round(tot_oi_coins, 2), "fr8": fr8 if fr8 is not None else 0.0})
        h_clean = h_clean[-720:]
        new_sym_hist[sym] = h_clean

        prev_24h = next((x for x in reversed(h_clean) if now_ms - safe_float(x.get("ts")) >= 20 * 3_600_000), None)
        oi_delta_24h = None
        if prev_24h and safe_float(prev_24h.get("oiCoins")) > 0:
            p_oi = safe_float(prev_24h.get("oiCoins"))
            oi_delta_24h = round(((tot_oi_coins - p_oi) / p_oi) * 100.0, 2)

        fr_24h_list = [safe_float(x.get("fr8")) for x in h_clean if now_ms - safe_float(x.get("ts")) <= 24 * 3_600_000]
        fr_vel = round(fr8 - (sum(fr_24h_list) / len(fr_24h_list)), 4) if fr8 is not None and fr_24h_list else None

        oi_z = z_score(tot_oi_coins, [safe_float(x.get("oiCoins")) for x in h_clean])
        fr_z = z_score(fr8, [safe_float(x.get("fr8")) for x in h_clean]) if fr8 is not None else None

        mcap = mcap_map.get(sym, 0.0)
        sp_vol = spot_vol_map.get(sym, 0.0)
        tot_vol = sp_vol + tot_perp_vol

        item: dict[str, Any] = {
            "symbol": sym,
            "price": round(px, 6 if px < 1 else 2),
            "oiCoins": round(tot_oi_coins, 2),
            "oiUsd": round(tot_oi_usd),
            "oiCoinsDelta24hPct": oi_delta_24h,
            "oiCoinsZ30d": oi_z,
            "funding8hEqPct": fr8,
            "fundingAprPct": apr,
            "fundingZ30d": fr_z,
            "fundingVelocity": fr_vel,
            "oiToMcapPct": round((tot_oi_usd / mcap) * 100.0, 2) if mcap > 0 else None,
            "spotDominancePct": round((sp_vol / tot_vol) * 100.0, 1) if tot_vol > 0 else None,
        }

        if sym in MAGNET_SYMBOLS and tot_oi_usd > 0 and px > 0:
            kl = fetch_bn_vision_klines(f"{sym}USDT", "1h", 72)
            ns, nl, unswept = build_1d_magnets(kl, tot_oi_usd, px)
            item["nearestShortMagnet"] = ns
            item["nearestLongMagnet"] = nl
            item["unsweptClusterUsd"] = unswept

        deriv_symbols[sym] = item

    # 3. Institutional flows
    btc_metrics = deriv_symbols.get("BTC", {})
    cb_prem = fetch_coinbase_premium_v2([safe_float(x) for x in cb_hist_in[-180:]])
    if cb_prem is not None:
        cb_hist_out = (cb_hist_in + [cb_prem["premiumPct"]])[-720:]
    else:
        cb_prem = flow_prev.get("coinbasePremium")
        cb_hist_out = cb_hist_in[-720:]

    etf_btc = fetch_etf_asset("BTC", btc_metrics, flow_prev.get("etfBtc"))
    etf_eth = fetch_etf_asset("ETH", deriv_symbols.get("ETH", {}), flow_prev.get("etfEth"))
    etf_sol = fetch_etf_asset("SOL", deriv_symbols.get("SOL", {}), flow_prev.get("etfSol"))
    stablecoins = fetch_stablecoins_v2(btc_mcap) or flow_prev.get("stablecoins")
    hlp_vault = fetch_hlp_vault() or flow_prev.get("hlpVault")
    market_cycle = compute_structural_cycle(btc_dom, eth_btc, eth_btc_24h) or flow_prev.get("marketCycle")

    dp = (stablecoins or {}).get("dryPowder") or {}
    tactical_flow = compute_tactical_flow(
        funding_z=btc_metrics.get("fundingZ30d"),
        oi_z=btc_metrics.get("oiCoinsZ30d"),
        etf_5d=(etf_btc or {}).get("net5dUsd"),
        cb_prem=(cb_prem or {}).get("premiumPct"),
        dp_30d=dp.get("dryPowderChange30dPct"),
        ssr=dp.get("ssr"),
        btc_dom=btc_dom,
        eth_btc_24h=eth_btc_24h,
        now_ms=now_ms,
    )

    quality = "FULL_FEED" if venue_count >= 4 and len(deriv_symbols) >= 10 else ("PARTIAL_VENUES" if venue_count >= 2 else "DEGRADED_EDGE")

    payload: dict[str, Any] = {
        "schemaVersion": 2,
        "updatedAt": now_ms,
        "source": "kronos-feed",
        "telemetryQuality": quality,
        "coinbasePremium": cb_prem,
        "etfBtc": etf_btc,
        "etfEth": etf_eth,
        "etfSol": etf_sol,
        "stablecoins": stablecoins,
        "marketCycle": market_cycle,
        "tacticalFlow": tactical_flow,
        "hlpVault": hlp_vault,
        "derivativesSymbols": deriv_symbols,
    }

    # Security guardrail: public feed MUST NEVER carry botHints
    assert "botHints" not in payload, "Refusing to write private botHints to public feed"

    (out_dir / "derivatives-flow.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    (out_dir / "derivatives-history.json").write_text(
        json.dumps({"updatedAt": now_ms, "cbPremium": cb_hist_out, "symbols": new_sym_hist}, separators=(",", ":")),
        encoding="utf-8",
    )
    size_kb = (out_dir / "derivatives-flow.json").stat().st_size / 1024.0
    print(
        f"[ok] derivatives-flow.json ({size_kb:.1f} KB) | venues={venue_count} | syms={len(deriv_symbols)} | quality={quality}"
    )


if __name__ == "__main__":
    main()
