#!/usr/bin/env python3
"""
GOAT Crypto Hub — TAB-01 Options & Volatility Lab Collector ($0/month)
Collects Deribit + OKX BTC/ETH Options chains, computes Dealer Gamma Exposure (GEX),
Zero-Gamma Flip, 25-Delta Skew (7D/30D), Max Pain, DVOL vs Realized Vol (30D),
and scans Top 80-100 liquid CEX coins (4H + 1D) for Volatility Squeeze & NR7.
Outputs compact options-vol.json (< 120 KB) for GitHub Actions feed.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-OptionsVolCollector/1.0)"
HTTP_TIMEOUT_SEC = 10

MONTH_MAP = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
MONTH_REV = {v: k for k, v in MONTH_MAP.items()}

DERIBIT_RE = re.compile(r"^(BTC|ETH)-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:\.\d+)?)-(C|P)$")
OKX_OPT_RE = re.compile(
    r"^(BTC|ETH)-USD(?:_[A-Z0-9]+)?-(\d{2})(\d{2})(\d{2})-(\d+(?:\.\d+)?)-(C|P)$"
)

EXCLUDED_BASES = {
    "USDT",
    "USDC",
    "FDUSD",
    "TUSD",
    "BUSD",
    "DAI",
    "USDE",
    "USDP",
    "PYUSD",
    "USD1",
    "USDD",
    "FRAX",
    "LUSD",
    "GUSD",
    "RLUSD",
    "USD0",
    "EUR",
    "EURI",
    "AEUR",
    "GBP",
    "TRY",
    "BRL",
    "JPY",
    "PAXG",
    "XAUT",
    "WBTC",
    "WBETH",
    "STETH",
    "BNSOL",
    "CBETH",
    "RETH",
}


def fetch_json(url: str, timeout: int = HTTP_TIMEOUT_SEC, retries: int = 2) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < retries:
                time.sleep(0.35 * (attempt + 1))
    if last_err:
        print(f"[warn] fetch failed {url}: {last_err}")
    return None


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_greeks(
    fwd_or_spot: float,
    strike: float,
    dte_years: float,
    iv_pct: float,
    opt_type: str,
    spot_for_gamma: float | None = None,
) -> tuple[float, float]:
    """
    Black-76 / Black-Scholes (r=0) Delta & Gamma per $1 underlying move.
    Returns (delta, gamma_per_usd).
    """
    if fwd_or_spot <= 0 or strike <= 0 or dte_years <= 1e-6 or iv_pct <= 0:
        return (0.0, 0.0)
    sigma = clamp(iv_pct / 100.0, 0.05, 5.0)
    sqrt_t = math.sqrt(dte_years)
    denom_vol = sigma * sqrt_t
    if denom_vol <= 1e-8:
        return (0.0, 0.0)
    d1 = (math.log(fwd_or_spot / strike) + 0.5 * sigma * sigma * dte_years) / denom_vol
    if abs(d1) > 12.0:
        delta = 1.0 if (opt_type == "C" and d1 > 0) else (-1.0 if (opt_type == "P" and d1 < 0) else 0.0)
        return (delta, 0.0)
    nd1 = norm_cdf(d1)
    delta = nd1 if opt_type == "C" else (nd1 - 1.0)
    ref_spot = spot_for_gamma if (spot_for_gamma and spot_for_gamma > 0) else fwd_or_spot
    gamma = norm_pdf(d1) / (ref_spot * denom_vol)
    return (delta, gamma)


def format_expiry_code(dt: datetime) -> str:
    return f"{dt.day}{MONTH_REV[dt.month]}{str(dt.year)[-2:]}"


def parse_deribit_instrument(name: str) -> dict[str, Any] | None:
    m = DERIBIT_RE.match(name.strip().upper())
    if not m:
        return None
    sym, dd_s, mmm_s, yy_s, strike_s, opt_type = m.groups()
    month = MONTH_MAP.get(mmm_s)
    if not month:
        return None
    year = 2000 + int(yy_s)
    day = int(dd_s)
    try:
        dt = datetime(year, month, day, 8, 0, 0, tzinfo=timezone.utc)
    except ValueError:
        return None
    return {
        "symbol": sym,
        "expiryDate": dt.strftime("%Y-%m-%d"),
        "expiryCode": format_expiry_code(dt),
        "expiryTs": int(dt.timestamp() * 1000),
        "strike": float(strike_s),
        "optType": opt_type,
    }


def parse_okx_instrument(inst_id: str) -> dict[str, Any] | None:
    m = OKX_OPT_RE.match(inst_id.strip().upper())
    if not m:
        return None
    sym, yy_s, mm_s, dd_s, strike_s, opt_type = m.groups()
    year = 2000 + int(yy_s)
    month = int(mm_s)
    day = int(dd_s)
    try:
        dt = datetime(year, month, day, 8, 0, 0, tzinfo=timezone.utc)
    except ValueError:
        return None
    return {
        "symbol": sym,
        "expiryDate": dt.strftime("%Y-%m-%d"),
        "expiryCode": format_expiry_code(dt),
        "expiryTs": int(dt.timestamp() * 1000),
        "strike": float(strike_s),
        "optType": opt_type,
    }


def is_last_friday_of_month(dt: datetime) -> bool:
    if dt.weekday() != 4:
        return False
    next_week = dt + timedelta(days=7)
    return next_week.month != dt.month


def compute_max_pain(strike_rows: list[dict[str, float]], fallback_spot: float) -> float:
    active = [
        r
        for r in strike_rows
        if (r.get("callOiCoins", 0.0) + r.get("putOiCoins", 0.0)) > 0
    ]
    if not active:
        return round(fallback_spot, 2)
    candidates = sorted({float(r["strike"]) for r in active})
    best_strike = candidates[0]
    min_pain: float | None = None
    for k in candidates:
        pain = 0.0
        for r in active:
            s = float(r["strike"])
            c_oi = float(r.get("callOiCoins", 0.0))
            p_oi = float(r.get("putOiCoins", 0.0))
            if k > s and c_oi > 0:
                pain += (k - s) * c_oi
            if s > k and p_oi > 0:
                pain += (s - k) * p_oi
        if min_pain is None or pain < min_pain:
            min_pain = pain
            best_strike = k
    return best_strike


def find_zero_gamma_flip(contracts: list[dict[str, Any]], spot: float) -> float | None:
    if spot <= 0 or not contracts:
        return None

    def net_gex_at(s_eval: float) -> float:
        total = 0.0
        s2_01 = s_eval * s_eval * 0.01
        for c in contracts:
            oi = c["oiCoins"]
            if oi <= 0:
                continue
            dte_y = c["dteYears"]
            iv_pct = c["ivPct"]
            if dte_y <= 1e-5 or iv_pct <= 0:
                continue
            _, gam = bs_greeks(s_eval, c["strike"], dte_y, iv_pct, c["optType"], s_eval)
            gex = oi * gam * s2_01
            total += gex if c["optType"] == "C" else -gex
        return total

    steps = 120
    lo_s = spot * 0.70
    hi_s = spot * 1.30
    step_w = (hi_s - lo_s) / steps
    grid_s = [lo_s + i * step_w for i in range(steps + 1)]
    grid_g = [net_gex_at(s) for s in grid_s]

    crossings: list[float] = []
    for i in range(steps):
        g_a = grid_g[i]
        g_b = grid_g[i + 1]
        if g_a == 0:
            crossings.append(grid_s[i])
        elif (g_a < 0 < g_b) or (g_a > 0 > g_b):
            denom = g_b - g_a
            frac = -g_a / denom if abs(denom) > 1e-12 else 0.5
            crossings.append(grid_s[i] + clamp(frac, 0.0, 1.0) * (grid_s[i + 1] - grid_s[i]))

    if not crossings:
        return None
    closest = min(crossings, key=lambda x: abs(x - spot))
    return round(closest, 2 if spot < 5000 else 0)


def interpolate_25d_iv(contracts: list[dict[str, Any]], opt_type: str) -> float | None:
    target = 0.25 if opt_type == "C" else -0.25
    pts: list[tuple[float, float]] = []
    for c in contracts:
        if c["optType"] != opt_type or c["ivPct"] <= 0:
            continue
        d = c["delta"]
        if opt_type == "C" and 0.08 <= d <= 0.48:
            pts.append((d, c["ivPct"]))
        elif opt_type == "P" and -0.48 <= d <= -0.08:
            pts.append((d, c["ivPct"]))
    if not pts:
        return None
    pts.sort(key=lambda x: x[0])
    below = [p for p in pts if p[0] <= target]
    above = [p for p in pts if p[0] >= target]
    if below and above:
        d_lo, iv_lo = below[-1]
        d_hi, iv_hi = above[0]
        if abs(d_hi - d_lo) < 1e-6:
            return (iv_lo + iv_hi) / 2.0
        w = (target - d_lo) / (d_hi - d_lo)
        return iv_lo + w * (iv_hi - iv_lo)
    closest = min(pts, key=lambda p: abs(p[0] - target))
    return closest[1]


def interpolate_by_dte(points: list[tuple[float, float]], target_dte: float) -> float:
    if not points:
        return 0.0
    pts = sorted(points, key=lambda x: x[0])
    if target_dte <= pts[0][0]:
        return pts[0][1]
    if target_dte >= pts[-1][0]:
        return pts[-1][1]
    for i in range(len(pts) - 1):
        t0, v0 = pts[i]
        t1, v1 = pts[i + 1]
        if t0 <= target_dte <= t1:
            if abs(t1 - t0) < 1e-6:
                return v0
            w = (target_dte - t0) / (t1 - t0)
            return v0 + w * (v1 - v0)
    return pts[-1][1]


def select_chart_strikes(
    strike_map: dict[float, dict[str, float]],
    spot: float,
    must_keep: set[float],
    max_count: int = 26,
) -> list[dict[str, Any]]:
    all_rows = list(strike_map.values())
    if not all_rows:
        return []
    in_band = [
        r
        for r in all_rows
        if (0.62 * spot <= r["strike"] <= 1.42 * spot) or (r["strike"] in must_keep)
    ]
    pool = in_band if len(in_band) >= 8 else all_rows
    pool_sorted_importance = sorted(
        pool,
        key=lambda r: (
            1 if r["strike"] in must_keep else 0,
            r["callOiUsd"] + r["putOiUsd"] + abs(r["netGexUsd"]),
        ),
        reverse=True,
    )
    chosen = pool_sorted_importance[:max_count]
    chosen.sort(key=lambda r: r["strike"])
    return [
        {
            "strike": round(r["strike"], 2) if r["strike"] % 1 else int(r["strike"]),
            "callOiCoins": round(r["callOiCoins"], 2),
            "putOiCoins": round(r["putOiCoins"], 2),
            "callOiUsd": round(r["callOiUsd"]),
            "putOiUsd": round(r["putOiUsd"]),
            "callGexUsd": round(r["callGexUsd"]),
            "putGexUsd": round(r["putGexUsd"]),
            "netGexUsd": round(r["netGexUsd"]),
        }
        for r in chosen
    ]


def top_walls(
    strike_map: dict[float, dict[str, float]], side: str, top_n: int = 2
) -> list[dict[str, Any]]:
    coin_key = "callOiCoins" if side == "C" else "putOiCoins"
    usd_key = "callOiUsd" if side == "C" else "putOiUsd"
    rows = [r for r in strike_map.values() if r[coin_key] > 0]
    rows.sort(key=lambda r: r[coin_key], reverse=True)
    out = []
    for r in rows[:top_n]:
        s = r["strike"]
        out.append(
            {
                "strike": round(s, 2) if s % 1 else int(s),
                "oiCoins": round(r[coin_key], 2),
                "oiUsd": round(r[usd_key]),
            }
        )
    return out


def fetch_spot_klines(symbol: str, interval: str, limit: int) -> list[dict[str, float]]:
    """
    Returns oldest-first OHLC candles [{ts, open, high, low, close}] using
    Binance Vision primary -> Gate.io fallback -> OKX fallback (0% geo-block).
    """
    bn_url = (
        f"https://data-api.binance.vision/api/v3/klines"
        f"?symbol={symbol}USDT&interval={interval}&limit={limit}"
    )
    bn = fetch_json(bn_url, timeout=8, retries=1)
    if isinstance(bn, list) and len(bn) >= 20:
        out = []
        for row in bn:
            try:
                ts = int(row[0])
                o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                if c > 0 and h >= l > 0:
                    out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c})
            except (ValueError, TypeError, IndexError):
                continue
        if len(out) >= 20:
            return out

    gate_iv = "4h" if interval == "4h" else "1d"
    gt_url = (
        f"https://api.gateio.ws/api/v4/spot/candlesticks"
        f"?currency_pair={symbol}_USDT&interval={gate_iv}&limit={limit}"
    )
    gt = fetch_json(gt_url, timeout=8, retries=1)
    if isinstance(gt, list) and len(gt) >= 20:
        out = []
        for row in gt:
            try:
                ts = int(float(row[0]) * 1000)
                c, h, l, o = float(row[2]), float(row[3]), float(row[4]), float(row[5])
                if c > 0 and h >= l > 0:
                    out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c})
            except (ValueError, TypeError, IndexError):
                continue
        out.sort(key=lambda x: x["ts"])
        if len(out) >= 20:
            return out

    okx_bar = "4H" if interval == "4h" else "1D"
    okx_url = (
        f"https://www.okx.com/api/v5/market/candles"
        f"?instId={symbol}-USDT&bar={okx_bar}&limit={min(limit, 300)}"
    )
    okx = fetch_json(okx_url, timeout=8, retries=1)
    if isinstance(okx, dict) and okx.get("code") == "0" and isinstance(okx.get("data"), list):
        out = []
        for row in okx["data"]:
            try:
                ts = int(row[0])
                o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                if c > 0 and h >= l > 0:
                    out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c})
            except (ValueError, TypeError, IndexError):
                continue
        out.sort(key=lambda x: x["ts"])
        if len(out) >= 20:
            return out

    return []


def compute_rolling_rv_by_date(daily_candles: list[dict[str, float]], window: int = 15) -> dict[str, float]:
    """
    Computes annualized rolling realized volatility (%) from daily log returns,
    matching Deribit's 15-day annualized historical volatility convention.
    """
    if len(daily_candles) < window + 2:
        return {}
    log_rets: list[tuple[int, float]] = []
    for i in range(1, len(daily_candles)):
        c_prev = daily_candles[i - 1]["close"]
        c_curr = daily_candles[i]["close"]
        if c_prev > 0 and c_curr > 0:
            log_rets.append((int(daily_candles[i]["ts"]), math.log(c_curr / c_prev)))

    rv_by_day: dict[str, float] = {}
    for i in range(window - 1, len(log_rets)):
        seg = [r[1] for r in log_rets[i - window + 1 : i + 1]]
        mean = sum(seg) / len(seg)
        var = sum((x - mean) ** 2 for x in seg) / max(1, len(seg) - 1)
        rv_pct = math.sqrt(var * 365.0) * 100.0
        dt_key = datetime.fromtimestamp(log_rets[i][0] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        rv_by_day[dt_key] = rv_pct
    return rv_by_day


def collect_asset_options(symbol: str, now_ms: int) -> dict[str, Any]:
    day_ms = 86_400_000
    deribit_base = "https://www.deribit.com/api/v2/public"
    okx_base = "https://www.okx.com/api/v5/public"

    urls = {
        "db_book": f"{deribit_base}/get_book_summary_by_currency?currency={symbol}&kind=option",
        "db_dvol_1d": (
            f"{deribit_base}/get_volatility_index_data?currency={symbol}"
            f"&resolution=86400&start_timestamp={now_ms - 366 * day_ms}&end_timestamp={now_ms}"
        ),
        "db_dvol_1h": (
            f"{deribit_base}/get_volatility_index_data?currency={symbol}"
            f"&resolution=3600&start_timestamp={now_ms - 3 * day_ms}&end_timestamp={now_ms}"
        ),
        "db_hv": f"{deribit_base}/get_historical_volatility?currency={symbol}",
        "okx_opt": f"{okx_base}/opt-summary?uly={symbol}-USD",
        "okx_oi": f"{okx_base}/open-interest?instType=OPTION&uly={symbol}-USD",
    }

    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        futs = {k: pool.submit(fetch_json, u) for k, u in urls.items()}
        spot_fut = pool.submit(fetch_spot_klines, symbol, "1d", 65)
        raw = {k: f.result() for k, f in futs.items()}
        daily_spot = spot_fut.result()

    # 1. Spot Price fallback chain
    spot_price = daily_spot[-1]["close"] if daily_spot else 0.0

    # 2. Index OKX Greeks + OI by (expiryDate, strike, optType)
    okx_oi_map: dict[tuple[str, float, str], float] = {}
    okx_oi_rows = (raw.get("okx_oi") or {}).get("data") or []
    for row in okx_oi_rows:
        parsed = parse_okx_instrument(str(row.get("instId") or ""))
        if not parsed:
            continue
        oi_ccy = float(row.get("oiCcy") or 0.0)
        if oi_ccy > 0:
            key = (parsed["expiryDate"], parsed["strike"], parsed["optType"])
            okx_oi_map[key] = okx_oi_map.get(key, 0.0) + oi_ccy

    okx_greek_map: dict[tuple[str, float, str], dict[str, float]] = {}
    okx_opt_rows = (raw.get("okx_opt") or {}).get("data") or []
    for row in okx_opt_rows:
        parsed = parse_okx_instrument(str(row.get("instId") or ""))
        if not parsed:
            continue
        key = (parsed["expiryDate"], parsed["strike"], parsed["optType"])
        try:
            delta = float(row.get("delta") or row.get("deltaBS") or 0.0)
            gamma = float(row.get("gammaBS") or row.get("gamma") or 0.0)
            mark_vol_pct = float(row.get("markVol") or 0.0) * 100.0
            fwd_px = float(row.get("fwdPx") or 0.0)
            if spot_price <= 0 and fwd_px > 0:
                spot_price = fwd_px
            okx_greek_map[key] = {
                "delta": delta,
                "gamma": gamma,
                "ivPct": mark_vol_pct,
                "fwdPx": fwd_px,
                "expiryTs": parsed["expiryTs"],
                "expiryCode": parsed["expiryCode"],
            }
        except (ValueError, TypeError):
            continue

    # 3. Merge Deribit Option Chain + OKX Option Chain
    merged_contracts: dict[tuple[str, float, str], dict[str, Any]] = {}
    db_book_rows = (raw.get("db_book") or {}).get("result") or []
    underlyings_near: list[tuple[int, float]] = []

    for row in db_book_rows:
        parsed = parse_deribit_instrument(str(row.get("instrument_name") or ""))
        if not parsed:
            continue
        exp_ts = int(parsed["expiryTs"])
        if exp_ts <= now_ms + 10 * 60_000:
            continue
        u_px = float(row.get("underlying_price") or 0.0)
        if u_px > 0:
            underlyings_near.append((exp_ts, u_px))
        oi_coins = float(row.get("open_interest") or 0.0)
        mark_iv = float(row.get("mark_iv") or 0.0)
        key = (parsed["expiryDate"], parsed["strike"], parsed["optType"])
        merged_contracts[key] = {
            "expiryDate": parsed["expiryDate"],
            "expiryCode": parsed["expiryCode"],
            "expiryTs": exp_ts,
            "strike": parsed["strike"],
            "optType": parsed["optType"],
            "oiCoins": max(0.0, oi_coins) + okx_oi_map.get(key, 0.0),
            "ivPct": mark_iv,
            "fwdPx": u_px,
        }

    if spot_price <= 0 and underlyings_near:
        underlyings_near.sort(key=lambda x: x[0])
        spot_price = underlyings_near[0][1]

    # Add OKX-only contracts not present in Deribit
    for key, okx_g in okx_greek_map.items():
        if key in merged_contracts:
            continue
        exp_ts = int(okx_g["expiryTs"])
        if exp_ts <= now_ms + 10 * 60_000:
            continue
        oi_c = okx_oi_map.get(key, 0.0)
        if oi_c <= 0 and okx_g["ivPct"] <= 0:
            continue
        merged_contracts[key] = {
            "expiryDate": key[0],
            "expiryCode": okx_g["expiryCode"],
            "expiryTs": exp_ts,
            "strike": key[1],
            "optType": key[2],
            "oiCoins": oi_c,
            "ivPct": okx_g["ivPct"],
            "fwdPx": okx_g["fwdPx"] or spot_price,
        }

    # 4. Enrich every contract with exact Delta, Gamma, and Dealer GEX
    contracts_list: list[dict[str, Any]] = []
    spot_sq_01 = spot_price * spot_price * 0.01

    for key, c in merged_contracts.items():
        dte_days = max(0.01, (c["expiryTs"] - now_ms) / 86_400_000.0)
        dte_years = dte_days / 365.0
        okx_g = okx_greek_map.get(key)
        iv_pct = c["ivPct"] if c["ivPct"] > 0 else (okx_g["ivPct"] if okx_g else 0.0)
        fwd = c["fwdPx"] if c["fwdPx"] > 0 else (okx_g["fwdPx"] if okx_g and okx_g["fwdPx"] > 0 else spot_price)

        bs_delta, bs_gamma = bs_greeks(fwd, c["strike"], dte_years, iv_pct if iv_pct > 0 else 60.0, c["optType"], spot_price)
        if okx_g and okx_g["gamma"] > 0 and abs(okx_g["delta"]) <= 1.05:
            delta = okx_g["delta"]
            gamma = okx_g["gamma"]
        else:
            delta = bs_delta
            gamma = bs_gamma

        oi = c["oiCoins"]
        gex_abs = oi * gamma * spot_sq_01
        call_gex = gex_abs if c["optType"] == "C" else 0.0
        put_gex = -gex_abs if c["optType"] == "P" else 0.0

        c_enriched = {
            **c,
            "ivPct": iv_pct,
            "fwdPx": fwd,
            "dteDays": dte_days,
            "dteYears": dte_years,
            "delta": delta,
            "gamma": gamma,
            "callGexUsd": call_gex,
            "putGexUsd": put_gex,
            "netGexUsd": call_gex + put_gex,
        }
        contracts_list.append(c_enriched)

    # 5. Aggregate All-Chain Strike Profile & Totals
    all_strikes_map: dict[float, dict[str, float]] = {}
    by_expiry: dict[str, list[dict[str, Any]]] = {}
    total_call_oi = 0.0
    total_put_oi = 0.0
    total_call_gex = 0.0
    total_put_gex = 0.0

    for c in contracts_list:
        by_expiry.setdefault(c["expiryDate"], []).append(c)
        oi = c["oiCoins"]
        s = c["strike"]
        row = all_strikes_map.setdefault(
            s,
            {
                "strike": s,
                "callOiCoins": 0.0,
                "putOiCoins": 0.0,
                "callOiUsd": 0.0,
                "putOiUsd": 0.0,
                "callGexUsd": 0.0,
                "putGexUsd": 0.0,
                "netGexUsd": 0.0,
            },
        )
        if c["optType"] == "C":
            row["callOiCoins"] += oi
            row["callOiUsd"] += oi * spot_price
            total_call_oi += oi
        else:
            row["putOiCoins"] += oi
            row["putOiUsd"] += oi * spot_price
            total_put_oi += oi
        row["callGexUsd"] += c["callGexUsd"]
        row["putGexUsd"] += c["putGexUsd"]
        row["netGexUsd"] += c["netGexUsd"]
        total_call_gex += c["callGexUsd"]
        total_put_gex += c["putGexUsd"]

    net_gex_usd = total_call_gex + total_put_gex
    gamma_threshold = 15_000_000 if symbol == "BTC" else 5_000_000
    if net_gex_usd > gamma_threshold:
        gamma_regime = "POSITIVE_GAMMA"
    elif net_gex_usd < -gamma_threshold:
        gamma_regime = "NEGATIVE_GAMMA"
    else:
        gamma_regime = "NEUTRAL_GAMMA"

    zero_gamma_flip = find_zero_gamma_flip(contracts_list, spot_price)
    pcr_all = round(total_put_oi / max(1e-6, total_call_oi), 2) if total_call_oi > 0 else 1.0

    # 6. Per-Expiry Summaries, Term Structure, and 25D Skew
    expiry_metas: list[dict[str, Any]] = []
    atm_iv_points: list[tuple[float, float]] = []
    skew_points: list[tuple[float, float]] = []
    term_curve: list[dict[str, Any]] = []

    for exp_date, exp_contracts in sorted(by_expiry.items(), key=lambda kv: kv[0]):
        exp_ts = exp_contracts[0]["expiryTs"]
        exp_code = exp_contracts[0]["expiryCode"]
        dte_days = max(0.01, (exp_ts - now_ms) / 86_400_000.0)
        dt_utc = datetime.fromtimestamp(exp_ts / 1000.0, tz=timezone.utc)

        strike_map_e: dict[float, dict[str, float]] = {}
        c_oi_e = 0.0
        p_oi_e = 0.0
        for c in exp_contracts:
            s = c["strike"]
            oi = c["oiCoins"]
            r = strike_map_e.setdefault(
                s,
                {
                    "strike": s,
                    "callOiCoins": 0.0,
                    "putOiCoins": 0.0,
                    "callOiUsd": 0.0,
                    "putOiUsd": 0.0,
                    "callGexUsd": 0.0,
                    "putGexUsd": 0.0,
                    "netGexUsd": 0.0,
                },
            )
            if c["optType"] == "C":
                r["callOiCoins"] += oi
                r["callOiUsd"] += oi * spot_price
                c_oi_e += oi
            else:
                r["putOiCoins"] += oi
                r["putOiUsd"] += oi * spot_price
                p_oi_e += oi
            r["callGexUsd"] += c["callGexUsd"]
            r["putGexUsd"] += c["putGexUsd"]
            r["netGexUsd"] += c["netGexUsd"]

        # ATM IV for this expiry
        valid_iv_c = [c for c in exp_contracts if c["ivPct"] > 0]
        atm_iv: float | None = None
        if valid_iv_c:
            ref_fwd = valid_iv_c[0]["fwdPx"] if valid_iv_c[0]["fwdPx"] > 0 else spot_price
            valid_iv_c.sort(key=lambda c: abs(c["strike"] - ref_fwd))
            nearest_strike = valid_iv_c[0]["strike"]
            atm_candidates = [c["ivPct"] for c in valid_iv_c if abs(c["strike"] - nearest_strike) < 1e-6]
            atm_iv = sum(atm_candidates) / len(atm_candidates)

        if atm_iv and atm_iv > 0 and dte_days >= 0.8 and (c_oi_e + p_oi_e) > 0:
            atm_iv_points.append((dte_days, atm_iv))
            if len(term_curve) < 10 and dte_days <= 190:
                term_curve.append(
                    {
                        "expiryCode": exp_code,
                        "dteDays": round(dte_days, 1),
                        "atmIv": round(atm_iv, 2),
                    }
                )

        if dte_days >= 1.0:
            c25 = interpolate_25d_iv(exp_contracts, "C")
            p25 = interpolate_25d_iv(exp_contracts, "P")
            if c25 is not None and p25 is not None:
                skew_points.append((dte_days, p25 - c25))

        max_pain_e = compute_max_pain(list(strike_map_e.values()), spot_price)
        c_walls_e = top_walls(strike_map_e, "C", 2)
        p_walls_e = top_walls(strike_map_e, "P", 2)
        keep_e = {max_pain_e} | {float(w["strike"]) for w in c_walls_e} | {float(w["strike"]) for w in p_walls_e}

        expiry_metas.append(
            {
                "dt": dt_utc,
                "isFriday": dt_utc.weekday() == 4,
                "isMonthlyFriday": is_last_friday_of_month(dt_utc),
                "totalCoins": c_oi_e + p_oi_e,
                "summary": {
                    "expiryCode": exp_code,
                    "expiryDate": exp_date,
                    "expiryTs": exp_ts,
                    "dteDays": round(dte_days, 2),
                    "maxPain": round(max_pain_e, 2) if max_pain_e % 1 else int(max_pain_e),
                    "totalCallOiCoins": round(c_oi_e, 2),
                    "totalPutOiCoins": round(p_oi_e, 2),
                    "totalOiUsd": round((c_oi_e + p_oi_e) * spot_price),
                    "putCallOiRatio": round(p_oi_e / max(1e-6, c_oi_e), 2) if c_oi_e > 0 else 1.0,
                    "atmIv": round(atm_iv, 2) if atm_iv else None,
                    "callWalls": c_walls_e,
                    "putWalls": p_walls_e,
                    "strikes": select_chart_strikes(strike_map_e, spot_price, keep_e, 24),
                },
            }
        )

    active_expiries = [e for e in expiry_metas if e["totalCoins"] > 0] or expiry_metas
    fridays = [e for e in active_expiries if e["isFriday"]]
    nearest_meta = fridays[0] if fridays else (active_expiries[0] if active_expiries else None)

    monthly_candidates = [
        e
        for e in active_expiries
        if e["isMonthlyFriday"]
        and (nearest_meta is None or e["summary"]["expiryDate"] != nearest_meta["summary"]["expiryDate"])
    ]
    if monthly_candidates:
        monthly_meta = monthly_candidates[0]
    else:
        later = [
            e
            for e in active_expiries
            if nearest_meta is None or e["summary"]["expiryDate"] != nearest_meta["summary"]["expiryDate"]
        ]
        monthly_meta = max(later[:5], key=lambda x: x["totalCoins"]) if later else nearest_meta

    fallback_summary = {
        "expiryCode": "N/A",
        "expiryDate": datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "expiryTs": now_ms + 86_400_000,
        "dteDays": 1.0,
        "maxPain": round(spot_price),
        "totalCallOiCoins": 0,
        "totalPutOiCoins": 0,
        "totalOiUsd": 0,
        "putCallOiRatio": 1.0,
        "atmIv": None,
        "callWalls": [],
        "putWalls": [],
        "strikes": [],
    }
    nearest_summary = nearest_meta["summary"] if nearest_meta else fallback_summary
    monthly_summary = monthly_meta["summary"] if monthly_meta else nearest_summary

    # 7. DVOL 1Y Rank + 30D DVOL vs Realized Volatility Series
    dvol_1d_pts = ((raw.get("db_dvol_1d") or {}).get("result") or {}).get("data") or []
    dvol_1h_pts = ((raw.get("db_dvol_1h") or {}).get("result") or {}).get("data") or []
    hv_pts = (raw.get("db_hv") or {}).get("result") or []

    dvol_closes_1y: list[tuple[int, float]] = []
    for row in dvol_1d_pts:
        try:
            ts = int(row[0])
            close_v = float(row[4])
            if close_v > 0:
                dvol_closes_1y.append((ts, close_v))
        except (ValueError, TypeError, IndexError):
            continue
    dvol_closes_1y.sort(key=lambda x: x[0])

    live_dvol = 0.0
    if dvol_1h_pts:
        try:
            live_dvol = float(dvol_1h_pts[-1][4])
        except (ValueError, TypeError, IndexError):
            live_dvol = 0.0
    if live_dvol <= 0 and dvol_closes_1y:
        live_dvol = dvol_closes_1y[-1][1]

    iv_7d = interpolate_by_dte(atm_iv_points, 7.0) or live_dvol
    iv_30d = interpolate_by_dte(atm_iv_points, 30.0) or live_dvol
    if live_dvol <= 0:
        live_dvol = iv_30d

    if dvol_closes_1y:
        vals_1y = [v for _, v in dvol_closes_1y]
        dvol_min_1y = min(min(vals_1y), live_dvol)
        dvol_max_1y = max(max(vals_1y), live_dvol)
        span_1y = max(0.01, dvol_max_1y - dvol_min_1y)
        iv_rank_1y = clamp(((live_dvol - dvol_min_1y) / span_1y) * 100.0, 0.0, 100.0)
        iv_pct_1y = clamp(
            (sum(1 for v in vals_1y if v < live_dvol) / max(1, len(vals_1y))) * 100.0,
            0.0,
            100.0,
        )
    else:
        dvol_min_1y = live_dvol
        dvol_max_1y = live_dvol
        iv_rank_1y = 50.0
        iv_pct_1y = 50.0

    # Deribit HV by YYYY-MM-DD (covers latest ~16 days) + spot klines rolling 15D RV (covers full 30+ days)
    hv_by_day: dict[str, float] = {}
    latest_deribit_hv = 0.0
    for row in hv_pts:
        try:
            ts = int(row[0])
            hv_v = float(row[1])
            if hv_v > 0:
                dt_k = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                hv_by_day[dt_k] = hv_v
                latest_deribit_hv = hv_v
        except (ValueError, TypeError, IndexError):
            continue

    spot_rv_by_day = compute_rolling_rv_by_date(daily_spot, window=15)
    rv_30d = latest_deribit_hv
    if rv_30d <= 0 and spot_rv_by_day:
        rv_30d = list(spot_rv_by_day.values())[-1]
    if rv_30d <= 0:
        rv_30d = live_dvol

    vol_series_30d: list[dict[str, Any]] = []
    recent_30_dvol = dvol_closes_1y[-30:]
    last_rv_seen = rv_30d
    for idx, (ts, dv_val) in enumerate(recent_30_dvol):
        dt_obj = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
        dt_k = dt_obj.strftime("%Y-%m-%d")
        date_lbl = dt_obj.strftime("%d/%m")
        rv_val = hv_by_day.get(dt_k) or spot_rv_by_day.get(dt_k) or last_rv_seen
        last_rv_seen = rv_val
        use_dvol = live_dvol if idx == len(recent_30_dvol) - 1 and live_dvol > 0 else dv_val
        use_rv = rv_30d if idx == len(recent_30_dvol) - 1 and rv_30d > 0 else rv_val
        vol_series_30d.append(
            {
                "ts": ts,
                "date": date_lbl,
                "dvol": round(use_dvol, 2),
                "rv": round(use_rv, 2),
                "vrp": round(use_dvol - use_rv, 2),
            }
        )

    vrp_now = round(live_dvol - rv_30d, 2)
    term_spread = round(iv_7d - iv_30d, 2)
    if term_spread > 0.25:
        term_state = "BACKWARDATION"
    elif term_spread < -0.25:
        term_state = "CONTANGO"
    else:
        term_state = "FLAT"

    skew_7d = round(interpolate_by_dte(skew_points, 7.0), 2) if skew_points else 0.0
    skew_30d = round(interpolate_by_dte(skew_points, 30.0), 2) if skew_points else 0.0
    ref_skew = 0.6 * skew_7d + 0.4 * skew_30d
    if ref_skew >= 2.5:
        skew_sentiment = "PUT_FEAR_HEDGE"
    elif ref_skew <= -2.5:
        skew_sentiment = "CALL_FOMO"
    else:
        skew_sentiment = "BALANCED"

    c_walls_all = top_walls(all_strikes_map, "C", 2)
    p_walls_all = top_walls(all_strikes_map, "P", 2)
    keep_all = (
        {float(nearest_summary["maxPain"]), float(monthly_summary["maxPain"])}
        | {float(w["strike"]) for w in c_walls_all}
        | {float(w["strike"]) for w in p_walls_all}
    )
    if zero_gamma_flip:
        # Keep closest strike to zero-gamma flip as well
        if all_strikes_map:
            closest_zg = min(all_strikes_map.keys(), key=lambda k: abs(k - zero_gamma_flip))
            keep_all.add(closest_zg)

    return {
        "symbol": symbol,
        "spotPrice": round(spot_price, 2),
        "dvol30d": round(live_dvol, 2),
        "ivRank1y": round(iv_rank_1y, 1),
        "ivPercentile1y": round(iv_pct_1y, 1),
        "dvolMin1y": round(dvol_min_1y, 2),
        "dvolMax1y": round(dvol_max_1y, 2),
        "rv30d": round(rv_30d, 2),
        "vrp": vrp_now,
        "iv7d": round(iv_7d, 2),
        "iv30d": round(iv_30d, 2),
        "termStructure": term_state,
        "termSpread": term_spread,
        "termCurve": term_curve,
        "skew25d7d": skew_7d,
        "skew25d30d": skew_30d,
        "skewSentiment": skew_sentiment,
        "netGexUsd": round(net_gex_usd),
        "callGexUsd": round(total_call_gex),
        "putGexUsd": round(total_put_gex),
        "gammaRegime": gamma_regime,
        "gammaThresholdUsd": gamma_threshold,
        "zeroGammaFlip": zero_gamma_flip,
        "totalCallOiCoins": round(total_call_oi, 2),
        "totalPutOiCoins": round(total_put_oi, 2),
        "totalOiUsd": round((total_call_oi + total_put_oi) * spot_price),
        "putCallOiRatio": pcr_all,
        "nearestExpiry": nearest_summary,
        "monthlyExpiry": monthly_summary,
        "callWallsAll": c_walls_all,
        "putWallsAll": p_walls_all,
        "strikesAll": select_chart_strikes(all_strikes_map, spot_price, keep_all, 26),
        "volSeries30d": vol_series_30d,
    }


def percentile_rank(history: list[float], current: float) -> float:
    if len(history) <= 1:
        return 50.0
    below = sum(1 for x in history if x < current)
    equal = sum(1 for x in history if abs(x - current) <= 1e-12)
    # Strict rank so the 30-day minimum scores 0% and maximum scores 100%
    denom = max(1, len(history) - 1)
    adj = below + max(0, equal - 1) * 0.5
    return clamp((adj / denom) * 100.0, 0.0, 100.0)


def bb_width_series(closes: list[float], period: int = 20, mult: float = 2.0) -> list[float]:
    if len(closes) < period:
        return []
    out: list[float] = []
    for i in range(period - 1, len(closes)):
        win = closes[i - period + 1 : i + 1]
        mean = sum(win) / period
        if mean <= 0:
            continue
        var = sum((x - mean) ** 2 for x in win) / period
        sd = math.sqrt(var)
        width_pct = ((2.0 * mult * sd) / mean) * 100.0
        out.append(width_pct)
    return out


def atr14_pct_series(candles: list[dict[str, float]], period: int = 14) -> list[float]:
    if len(candles) < period + 1:
        return []
    trs: list[float] = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        prev_c = candles[i - 1]["close"]
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    if len(trs) < period:
        return []
    atr = sum(trs[:period]) / period
    out: list[float] = []
    c0 = candles[period]["close"]
    if c0 > 0:
        out.append((atr / c0) * 100.0)
    for idx in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[idx]) / period
        c_px = candles[idx + 1]["close"]
        if c_px > 0:
            out.append((atr / c_px) * 100.0)
    return out


def fetch_top_cex_universe(limit: int = 90) -> list[dict[str, Any]]:
    bn = fetch_json("https://data-api.binance.vision/api/v3/ticker/24hr", timeout=10, retries=1)
    candidates: list[dict[str, Any]] = []
    if isinstance(bn, list) and len(bn) > 50:
        for row in bn:
            sym_raw = str(row.get("symbol") or "")
            if not sym_raw.endswith("USDT"):
                continue
            base = sym_raw[:-4]
            if (
                not base
                or base in EXCLUDED_BASES
                or base.endswith(("UP", "DOWN", "BULL", "BEAR"))
                or not base.isalnum()
            ):
                continue
            try:
                px = float(row.get("lastPrice") or 0.0)
                qvol = float(row.get("quoteVolume") or 0.0)
                chg = float(row.get("priceChangePercent") or 0.0)
            except (ValueError, TypeError):
                continue
            if px > 0 and qvol >= 250_000:
                candidates.append(
                    {
                        "symbol": base,
                        "price": px,
                        "volume24hUsd": qvol,
                        "change24hPct": chg,
                    }
                )

    if len(candidates) < 30:
        okx = fetch_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT", timeout=10, retries=1)
        rows = (okx or {}).get("data") or []
        seen = {c["symbol"] for c in candidates}
        for row in rows:
            inst = str(row.get("instId") or "")
            if not inst.endswith("-USDT"):
                continue
            base = inst[:-5]
            if base in seen or base in EXCLUDED_BASES:
                continue
            try:
                px = float(row.get("last") or 0.0)
                open24 = float(row.get("open24h") or 0.0)
                qvol = float(row.get("volCcy24h") or 0.0)
                chg = ((px - open24) / open24 * 100.0) if open24 > 0 else 0.0
            except (ValueError, TypeError):
                continue
            if px > 0 and qvol >= 1_500_000:
                candidates.append(
                    {
                        "symbol": base,
                        "price": px,
                        "volume24hUsd": qvol,
                        "change24hPct": chg,
                    }
                )

    candidates.sort(key=lambda x: x["volume24hUsd"], reverse=True)
    return candidates[:limit]


def evaluate_coin_squeeze(item: dict[str, Any], now_ms: int) -> dict[str, Any] | None:
    sym = item["symbol"]
    candles_1d = fetch_spot_klines(sym, "1d", 60)
    if len(candles_1d) < 35:
        return None
    candles_4h = fetch_spot_klines(sym, "4h", 205)

    closes_1d = [c["close"] for c in candles_1d]
    price = item["price"] if item["price"] > 0 else closes_1d[-1]

    bb_1d_all = bb_width_series(closes_1d, 20, 2.0)
    if len(bb_1d_all) < 15:
        return None
    bb_1d_win = bb_1d_all[-30:]
    bb_1d_now = bb_1d_win[-1]
    bb_1d_rank = percentile_rank(bb_1d_win, bb_1d_now)

    if len(candles_4h) >= 45:
        closes_4h = [c["close"] for c in candles_4h]
        bb_4h_all = bb_width_series(closes_4h, 20, 2.0)
        bb_4h_win = bb_4h_all[-180:] if bb_4h_all else [bb_1d_now]
        bb_4h_now = bb_4h_win[-1]
        bb_4h_rank = percentile_rank(bb_4h_win, bb_4h_now)
    else:
        bb_4h_now = bb_1d_now * 0.45
        bb_4h_rank = bb_1d_rank

    bb_pct_rank = round(0.5 * bb_1d_rank + 0.5 * bb_4h_rank, 1)

    atr_all = atr14_pct_series(candles_1d, 14)
    if len(atr_all) < 10:
        return None
    atr_win = atr_all[-30:]
    atr_now = atr_win[-1]
    atr_rank = round(percentile_rank(atr_win, atr_now), 1)

    # Completed daily candles check for NR7 (exclude currently forming daily bar if < 22h elapsed)
    last_bar_age_ms = now_ms - int(candles_1d[-1]["ts"])
    completed_1d = candles_1d[:-1] if last_bar_age_ms < 22 * 3_600_000 and len(candles_1d) >= 8 else candles_1d
    recent_7_completed = completed_1d[-7:]
    ranges_7 = [
        ((c["high"] - c["low"]) / max(1e-12, c["low"])) * 100.0 for c in recent_7_completed
    ]
    is_nr7 = bool(len(ranges_7) == 7 and ranges_7[-1] <= min(ranges_7) + 1e-9)

    # 7D Box High/Low using 4H bars (42 bars = 7 days) or last 7 completed daily bars
    if len(candles_4h) >= 43:
        box_bars = candles_4h[-43:-1]
    else:
        box_bars = recent_7_completed
    box_high = max(b["high"] for b in box_bars)
    box_low = min(b["low"] for b in box_bars)
    if box_low <= 0 or box_high <= box_low:
        return None
    box_range_pct = ((box_high - box_low) / box_low) * 100.0
    pos_in_box = clamp(((price - box_low) / (box_high - box_low)) * 100.0, 0.0, 100.0)

    if price > box_high:
        nearest_edge = "BREAK_UP"
        dist_pct = ((price - box_high) / box_high) * 100.0
    elif price < box_low:
        nearest_edge = "BREAK_DOWN"
        dist_pct = ((box_low - price) / box_low) * 100.0
    else:
        dist_up = ((box_high - price) / price) * 100.0
        dist_dn = ((price - box_low) / price) * 100.0
        if dist_up <= dist_dn:
            nearest_edge = "UPPER"
            dist_pct = dist_up
        else:
            nearest_edge = "LOWER"
            dist_pct = dist_dn

    is_tight = bool(bb_pct_rank <= 15.0 and atr_rank <= 25.0)
    if is_tight:
        status = "TIGHT_SQUEEZE"
    elif bb_pct_rank <= 30.0 and (atr_rank <= 35.0 or is_nr7):
        status = "COMPRESSING"
    else:
        status = "NORMAL"

    return {
        "symbol": sym,
        "price": round(price, 6 if price < 1 else (4 if price < 100 else 2)),
        "change24hPct": round(float(item["change24hPct"]), 2),
        "volume24hUsd": round(float(item["volume24hUsd"])),
        "bbWidth4h": round(bb_4h_now, 2),
        "bbWidth1d": round(bb_1d_now, 2),
        "bbWidth4hRank": round(bb_4h_rank, 1),
        "bbWidth1dRank": round(bb_1d_rank, 1),
        "bbWidthPctRank": bb_pct_rank,
        "atr14Pct": round(atr_now, 2),
        "atrPctRank": atr_rank,
        "boxHigh": round(box_high, 6 if box_high < 1 else (4 if box_high < 100 else 2)),
        "boxLow": round(box_low, 6 if box_low < 1 else (4 if box_low < 100 else 2)),
        "boxRangePct": round(box_range_pct, 2),
        "positionInBoxPct": round(pos_in_box, 1),
        "distToBreakoutPct": round(dist_pct, 2),
        "nearestEdge": nearest_edge,
        "isNr7": is_nr7,
        "isTightSqueeze": is_tight,
        "status": status,
    }


def collect_vol_squeeze_radar(top_limit: int, now_ms: int) -> tuple[int, list[dict[str, Any]]]:
    universe = fetch_top_cex_universe(limit=top_limit)
    if not universe:
        return (0, [])
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=14) as pool:
        futs = [pool.submit(evaluate_coin_squeeze, item, now_ms) for item in universe]
        for f in concurrent.futures.as_completed(futs):
            res = f.result()
            if res is not None:
                results.append(res)

    status_rank = {"TIGHT_SQUEEZE": 0, "COMPRESSING": 1, "NORMAL": 2}
    results.sort(
        key=lambda r: (
            status_rank.get(r["status"], 3),
            r["bbWidthPctRank"] * 0.6 + r["atrPctRank"] * 0.4 - (4.0 if r["isNr7"] else 0.0),
        )
    )
    return (len(results), results[:25])


def derive_regime_hint(btc: dict[str, Any]) -> str:
    g_reg = btc.get("gammaRegime")
    t_str = btc.get("termStructure")
    net_gex = float(btc.get("netGexUsd") or 0.0)
    if g_reg == "NEGATIVE_GAMMA" or (t_str == "BACKWARDATION" and net_gex < 0):
        return "VOL_EXPANSION"
    if g_reg == "POSITIVE_GAMMA" and t_str != "BACKWARDATION":
        return "PIN_FADE"
    return "TRANSITION"


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect GOAT Options & Volatility Lab JSON feed.")
    parser.add_argument("--out-dir", required=True, help="Output directory for options-vol.json")
    parser.add_argument("--top-coins", type=int, default=90, help="Number of top CEX coins to scan (80-100)")
    args = parser.parse_args()

    t0 = time.time()
    now_ms = int(t0 * 1000)

    print("[options-vol] Collecting BTC & ETH options chains (Deribit + OKX)...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        btc_fut = pool.submit(collect_asset_options, "BTC", now_ms)
        eth_fut = pool.submit(collect_asset_options, "ETH", now_ms)
        btc_data = btc_fut.result()
        eth_data = eth_fut.result()

    if btc_data["spotPrice"] <= 0 or eth_data["spotPrice"] <= 0:
        raise RuntimeError("Failed to collect valid BTC/ETH options & spot telemetry.")

    print(f"[options-vol] Scanning Top {args.top_coins} CEX coins for 4H/1D Volatility Squeeze...")
    scanned_count, squeeze_top = collect_vol_squeeze_radar(args.top_coins, now_ms)

    payload = {
        "updatedAt": int(time.time() * 1000),
        "source": "kronos-feed",
        "regimeHint": derive_regime_hint(btc_data),
        "scannedCoinsCount": scanned_count,
        "btc": btc_data,
        "eth": eth_data,
        "volSqueezeTop": squeeze_top,
    }

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "options-vol.json"
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size_kb = len(encoded.encode("utf-8")) / 1024.0
    if size_kb >= 120.0:
        # Trim chart strikes slightly if ever near 120 KB budget
        for asset_key in ("btc", "eth"):
            payload[asset_key]["strikesAll"] = payload[asset_key]["strikesAll"][:18]
            payload[asset_key]["nearestExpiry"]["strikes"] = payload[asset_key]["nearestExpiry"]["strikes"][:16]
            payload[asset_key]["monthlyExpiry"]["strikes"] = payload[asset_key]["monthlyExpiry"]["strikes"][:16]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        size_kb = len(encoded.encode("utf-8")) / 1024.0

    tmp_path = out_dir / "options-vol.json.tmp"
    tmp_path.write_text(encoded, encoding="utf-8")
    os.replace(tmp_path, out_path)

    elapsed = time.time() - t0
    print(
        f"[options-vol] Saved {out_path} ({size_kb:.1f} KB in {elapsed:.1f}s) | "
        f"BTC Spot=${btc_data['spotPrice']} DVOL={btc_data['dvol30d']}% NetGEX=${btc_data['netGexUsd']:,} "
        f"({btc_data['gammaRegime']}) MaxPain=${btc_data['nearestExpiry']['maxPain']} | "
        f"ETH DVOL={eth_data['dvol30d']}% NetGEX=${eth_data['netGexUsd']:,} | "
        f"Scanned={scanned_count} SqueezeTop={len(squeeze_top)} RegimeHint={payload['regimeHint']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
