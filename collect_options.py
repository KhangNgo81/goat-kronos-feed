#!/usr/bin/env python3
"""
GOAT Crypto Hub — TAB-01 Options & Volatility Lab V2 Collector ($0/month)
Merges Deribit (Inverse + Linear USDC) + Bybit (mirror-resilient) + OKX BTC/ETH option chains,
computes unified Forward-Matched Black-76 Greeks (Delta, Gamma, Vanna, Charm), Scale-Invariant
& Local (±5%) GEX, Gamma Cliff (<48H), Multi-Root Zero-Gamma Flip, Yang-Zhang OHLC Realized Vol,
25D Skew & Butterfly, Forward Event Vol, rolling 90D GEX Z-score & T-0 Flow-Confidence via
self-contained options-history.json, and scans Top 95 Perp-tradable CEX coins for Vol Compression.
Outputs compact options-vol.json (< 120 KB) + options-history.json (< 25 KB).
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

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-OptionsVolCollector/2.0)"
HTTP_TIMEOUT_SEC = 10
DERIBIT_OI_LAG_MS = 8 * 3_600_000
DEFAULT_HISTORY_URL = (
    "https://raw.githubusercontent.com/KhangNgo81/goat-kronos-feed/feed/data/options-history.json"
)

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

DERIBIT_RE = re.compile(
    r"^(BTC|ETH)(?:_(USDC))?-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:\.\d+)?)-(C|P)$"
)
BYBIT_OPT_RE = re.compile(
    r"^(BTC|ETH)-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:\.\d+)?)-(C|P)(?:-(?:USDT|USDC))?$"
)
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
    "WETH",
    "XAU",
    "XAG",
    "GOLD",
    "SILVER",
    "OIL",
    "WTI",
    "BRENT",
    "BTCDOM",
    "SPCX",
    "SPACEX",
    "OPENAI",
    "ANTHROPIC",
    "ANT",
    "STRIPE",
    "NVDA",
    "TSLA",
    "AAPL",
    "MSFT",
    "AMZN",
    "META",
    "GOOG",
    "GOOGL",
    "MSTR",
    "COIN",
    "HOOD",
    "PLTR",
    "AMD",
    "NFLX",
    "INTC",
    "BABA",
    "ASML",
    "ARM",
    "TSM",
    "TSMC",
    "AVGO",
    "MU",
    "ORCL",
    "CRCL",
    "SPY",
    "QQQ",
    "SOXL",
    "TQQQ",
    "SQQQ",
    "NAS100",
    "SPX500",
    "US100",
    "US500",
    "US30",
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


def fetch_bybit_option_tickers(symbol: str) -> list[dict[str, Any]]:
    """
    Fetches Bybit V5 option tickers using api.bytick.com fallback so US-hosted
    GitHub Actions runners bypass api.bybit.com CloudFront 403 geo-blocks cleanly.
    """
    for host in ("https://api.bytick.com", "https://api.bybit.com"):
        url = f"{host}/v5/market/tickers?category=option&baseCoin={symbol}"
        res = fetch_json(url, timeout=9, retries=1)
        if isinstance(res, dict) and res.get("retCode") == 0:
            rows = (res.get("result") or {}).get("list") or []
            if isinstance(rows, list) and len(rows) > 0:
                return rows
    return []


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def round_price(px: float) -> float:
    if px < 1:
        return round(px, 6)
    if px < 100:
        return round(px, 4)
    return round(px, 2)


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def normalize_iv_pct(raw_iv: float) -> float:
    if not math.isfinite(raw_iv) or raw_iv <= 0:
        return 0.0
    # Bybit markIv and OKX markVol come in decimal (e.g. 0.65 -> 65.0%)
    return raw_iv * 100.0 if raw_iv <= 6.5 else raw_iv


def b76_full_greeks(
    fwd: float,
    strike: float,
    dte_years: float,
    iv_pct: float,
    opt_type: str,
    spot_price: float,
    oi_coins: float = 0.0,
) -> dict[str, float]:
    """
    Unified Forward-Matched Black-76 (r = 0) Greeks & Dealer Exposures:
    - delta: Black-76 forward delta
    - gamma: per $1 underlying move
    - vannaUsd: Dealer Spot USD hedge flow on -1 vol pt IV drop
    - charmUsdPerDay: Dealer Spot USD hedge drift over +24h time decay
    """
    if fwd <= 0 or strike <= 0 or dte_years <= 1e-6 or iv_pct <= 0:
        return {"delta": 0.0, "gamma": 0.0, "vannaUsd": 0.0, "charmUsdPerDay": 0.0}
    sigma = clamp(iv_pct / 100.0, 0.05, 5.0)
    sqrt_t = math.sqrt(dte_years)
    denom = sigma * sqrt_t
    if denom <= 1e-8:
        return {"delta": 0.0, "gamma": 0.0, "vannaUsd": 0.0, "charmUsdPerDay": 0.0}

    d1 = (math.log(fwd / strike) + 0.5 * sigma * sigma * dte_years) / denom
    if abs(d1) > 12.0:
        delta = 1.0 if (opt_type == "C" and d1 > 0) else (-1.0 if (opt_type == "P" and d1 < 0) else 0.0)
        return {"delta": delta, "gamma": 0.0, "vannaUsd": 0.0, "charmUsdPerDay": 0.0}

    d2 = d1 - denom
    pdf = norm_pdf(d1)
    nd1 = norm_cdf(d1)
    delta = nd1 if opt_type == "C" else (nd1 - 1.0)
    gamma = pdf / (fwd * denom)

    vanna_usd = 0.0
    charm_usd = 0.0
    if oi_coins > 0 and spot_price > 0:
        q_dealer = oi_coins if opt_type == "C" else -oi_coins
        vanna_usd = -0.01 * q_dealer * pdf * (d2 / sigma) * spot_price
        t_safe = max(dte_years, 1.0 / 365.0)
        charm_usd = -q_dealer * pdf * (d2 / (2.0 * t_safe * 365.0)) * spot_price

    return {
        "delta": delta,
        "gamma": gamma,
        "vannaUsd": vanna_usd,
        "charmUsdPerDay": charm_usd,
    }


def format_expiry_code(dt: datetime) -> str:
    return f"{dt.day}{MONTH_REV[dt.month]}{str(dt.year)[-2:]}"


def parse_deribit_instrument(name: str) -> dict[str, Any] | None:
    m = DERIBIT_RE.match(name.strip().upper())
    if not m:
        return None
    sym, quote_ccy, dd_s, mmm_s, yy_s, strike_s, opt_type = m.groups()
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
        "venue": "Deribit-USDC" if quote_ccy == "USDC" else "Deribit-Inverse",
        "expiryDate": dt.strftime("%Y-%m-%d"),
        "expiryCode": format_expiry_code(dt),
        "expiryTs": int(dt.timestamp() * 1000),
        "strike": float(strike_s),
        "optType": opt_type,
    }


def parse_bybit_instrument(name: str) -> dict[str, Any] | None:
    m = BYBIT_OPT_RE.match(name.strip().upper())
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
        "venue": "Bybit",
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
        "venue": "OKX",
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


def find_zero_gamma_roots(
    contracts: list[dict[str, Any]], spot: float
) -> tuple[float | None, list[float]]:
    """
    Forward-Matched Black-76 Zero-Gamma solver across [0.60*Spot, 1.40*Spot].
    Shifts each expiry's forward F(T) proportionally with spot evaluation s_eval.
    Returns (closest_root, all_roots_sorted).
    """
    if spot <= 0 or not contracts:
        return (None, [])

    def net_gex_at(s_eval: float) -> float:
        total = 0.0
        s2_01 = s_eval * s_eval * 0.01
        scale = s_eval / spot
        for c in contracts:
            oi = c["oiCoins"]
            if oi <= 0:
                continue
            dte_y = c["dteYears"]
            iv_pct = c["ivPct"]
            if dte_y <= 1e-5 or iv_pct <= 0:
                continue
            f_eval = (c["fwdPx"] * scale) if c.get("fwdPx", 0.0) > 0 else s_eval
            g = b76_full_greeks(f_eval, c["strike"], dte_y, iv_pct, c["optType"], s_eval)
            gex = oi * g["gamma"] * s2_01
            total += gex if c["optType"] == "C" else -gex
        return total

    steps = 120
    lo_s = spot * 0.60
    hi_s = spot * 1.40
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
        return (None, [])
    decimals = 2 if spot < 5000 else 0
    rounded = sorted({round(x, decimals) if decimals else int(round(x)) for x in crossings})
    closest = min(rounded, key=lambda x: abs(x - spot))
    return (closest, rounded)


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
    max_count: int = 24,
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
            "vannaUsd": round(r.get("vannaUsd", 0.0)),
            "charmUsdPerDay": round(r.get("charmUsdPerDay", 0.0)),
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
    Returns oldest-first OHLCV candles [{ts, open, high, low, close, quoteVol}] using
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
                qv = float(row[7]) if len(row) > 7 else 0.0
                if c > 0 and h >= l > 0:
                    out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c, "quoteVol": qv})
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
                qv = float(row[1])
                c, h, l, o = float(row[2]), float(row[3]), float(row[4]), float(row[5])
                if c > 0 and h >= l > 0:
                    out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c, "quoteVol": qv})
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
                qv = float(row[7]) if len(row) > 7 else 0.0
                if c > 0 and h >= l > 0:
                    out.append({"ts": ts, "open": o, "high": h, "low": l, "close": c, "quoteVol": qv})
            except (ValueError, TypeError, IndexError):
                continue
        out.sort(key=lambda x: x["ts"])
        if len(out) >= 20:
            return out

    return []


def aggregate_4h_to_settlement_daily(
    candles_4h: list[dict[str, float]], now_ms: int, anchor_hour_utc: int = 8
) -> list[dict[str, float]]:
    """
    Aggregates completed 4H bars into 08:00 UTC options-settlement daily bars,
    strictly dropping any currently open 4H candle and incomplete trailing daily bar.
    """
    bar_4h_ms = 4 * 3_600_000
    day_ms = 86_400_000
    offset_ms = anchor_hour_utc * 3_600_000
    closed_4h = [c for c in candles_4h if now_ms - int(c["ts"]) >= bar_4h_ms - 60_000]
    buckets: dict[int, list[dict[str, float]]] = {}
    for c in sorted(closed_4h, key=lambda x: x["ts"]):
        shifted = int(c["ts"]) - offset_ms
        day_bucket = (shifted // day_ms) * day_ms + offset_ms
        buckets.setdefault(day_bucket, []).append(c)

    out: list[dict[str, float]] = []
    for day_ts in sorted(buckets.keys()):
        grp = buckets[day_ts]
        # Require at least 5 of 6 4H bars or completed past day
        if len(grp) < 5 and (now_ms - day_ts < day_ms):
            continue
        out.append(
            {
                "ts": day_ts,
                "open": grp[0]["open"],
                "high": max(x["high"] for x in grp),
                "low": min(x["low"] for x in grp),
                "close": grp[-1]["close"],
                "quoteVol": sum(x.get("quoteVol", 0.0) for x in grp),
            }
        )
    return out


def compute_yang_zhang_rv_window(bars: list[dict[str, float]], window: int) -> float:
    """
    Institutional Yang-Zhang OHLC Realized Volatility (% annualized, 365d crypto).
    """
    if len(bars) < window + 1:
        return 0.0
    seg = bars[-(window + 1) :]
    o_rets: list[float] = []
    c_rets: list[float] = []
    rs_terms: list[float] = []
    for i in range(1, len(seg)):
        prev_c = seg[i - 1]["close"]
        o = seg[i]["open"]
        h = seg[i]["high"]
        l = seg[i]["low"]
        c = seg[i]["close"]
        if prev_c <= 0 or o <= 0 or h <= 0 or l <= 0 or c <= 0:
            continue
        o_rets.append(math.log(o / prev_c))
        c_rets.append(math.log(c / o))
        rs_terms.append(math.log(h / c) * math.log(h / o) + math.log(l / c) * math.log(l / o))
    n = len(o_rets)
    if n < 3:
        return 0.0
    mean_o = sum(o_rets) / n
    mean_c = sum(c_rets) / n
    var_o = sum((x - mean_o) ** 2 for x in o_rets) / max(1, n - 1)
    var_c = sum((x - mean_c) ** 2 for x in c_rets) / max(1, n - 1)
    var_rs = sum(rs_terms) / n
    k = 0.34 / (1.34 + (n + 1.0) / max(1.0, n - 1.0))
    yz_var = max(0.0, var_o + k * var_c + (1.0 - k) * var_rs)
    return math.sqrt(yz_var * 365.0) * 100.0


def compute_rolling_yz_by_date(
    daily_candles: list[dict[str, float]], window: int = 14
) -> dict[str, float]:
    if len(daily_candles) < window + 2:
        return {}
    out: dict[str, float] = {}
    for end_idx in range(window + 1, len(daily_candles) + 1):
        sub = daily_candles[:end_idx]
        rv = compute_yang_zhang_rv_window(sub, window)
        if rv > 0:
            dt_key = datetime.fromtimestamp(sub[-1]["ts"] / 1000.0, tz=timezone.utc).strftime(
                "%Y-%m-%d"
            )
            out[dt_key] = rv
    return out


def fetch_perp_telemetry_map() -> dict[str, dict[str, float]]:
    """
    Fetches bulk USDT perpetual OI ($), 8h funding rate (%), and 24h perp volume ($)
    in 2 single bulk requests (Gate Futures + OKX Swap OI) with 0% geo-block risk.
    """
    perp_map: dict[str, dict[str, float]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        gt_fut = pool.submit(fetch_json, "https://api.gateio.ws/api/v4/futures/usdt/tickers", 9, 1)
        okx_fut = pool.submit(
            fetch_json, "https://www.okx.com/api/v5/public/open-interest?instType=SWAP", 9, 1
        )
        gt_rows = gt_fut.result()
        okx_res = okx_fut.result()

    if isinstance(gt_rows, list):
        for r in gt_rows:
            contract = str(r.get("contract") or "")
            if not contract.endswith("_USDT"):
                continue
            base = contract[:-5]
            try:
                mark_px = float(r.get("mark_price") or r.get("last") or 0.0)
                tot_sz = float(r.get("total_size") or 0.0)
                q_mult = float(r.get("quanto_multiplier") or 0.0)
                oi_usd = tot_sz * q_mult * mark_px if (mark_px > 0 and q_mult > 0) else 0.0
                fund_pct = float(r.get("funding_rate") or 0.0) * 100.0
                vol_usd = float(r.get("volume_24h_settle") or 0.0)
            except (ValueError, TypeError):
                continue
            if mark_px > 0:
                perp_map[base] = {
                    "oiUsd": max(0.0, oi_usd),
                    "funding8hPct": fund_pct,
                    "perpVol24hUsd": max(0.0, vol_usd),
                }

    okx_rows = (okx_res or {}).get("data") if isinstance(okx_res, dict) else None
    if isinstance(okx_rows, list):
        for r in okx_rows:
            inst = str(r.get("instId") or "")
            if not inst.endswith("-USDT-SWAP"):
                continue
            base = inst[:-10]
            try:
                oi_usd = float(r.get("oiUsd") or 0.0)
            except (ValueError, TypeError):
                continue
            if oi_usd > 0:
                cur = perp_map.setdefault(
                    base, {"oiUsd": 0.0, "funding8hPct": 0.0, "perpVol24hUsd": 0.0}
                )
                cur["oiUsd"] += oi_usd

    return perp_map


def load_rolling_history(out_dir: Path, history_url: str) -> dict[str, Any]:
    local_hist = out_dir / "options-history.json"
    if local_hist.exists():
        try:
            data = json.loads(local_hist.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    remote = fetch_json(history_url, timeout=5, retries=0)
    if isinstance(remote, dict):
        return remote
    return {"version": 2, "intraday": {"BTC": [], "ETH": []}, "dailyGex": {"BTC": [], "ETH": []}}


def evaluate_history_flow_and_zscore(
    history: dict[str, Any],
    symbol: str,
    now_ms: int,
    live_oi_coins: float,
    atm_iv_front: float,
    gex_to_vol_pct: float,
) -> tuple[float | None, str, str, float | None]:
    intraday_list: list[dict[str, float]] = list(
        (history.get("intraday") or {}).get(symbol) or []
    )
    daily_list: list[dict[str, Any]] = list(
        (history.get("dailyGex") or {}).get(symbol) or []
    )

    # 1. Compare against snapshot ~45m-180m ago for live T-0 OI & IV flow direction
    ref_snap: dict[str, float] | None = None
    for snap in reversed(intraday_list):
        age_min = (now_ms - float(snap.get("ts") or 0)) / 60_000.0
        if 15.0 <= age_min <= 240.0:
            ref_snap = snap
            break

    live_oi_delta_pct: float | None = None
    flow_conf = "MEDIUM"
    flow_bias = "MIXED"
    if ref_snap and float(ref_snap.get("liveOi", 0.0)) > 0:
        prev_oi = float(ref_snap["liveOi"])
        prev_iv = float(ref_snap.get("ivFront", atm_iv_front))
        live_oi_delta_pct = round(((live_oi_coins - prev_oi) / prev_oi) * 100.0, 2)
        d_iv = atm_iv_front - prev_iv
        if live_oi_delta_pct > 0.35 and d_iv > 0.45:
            # Active customer option buying -> Dealers pushed Short Gamma (squeeze risk!)
            flow_bias = "DEALER_SHORT_SQUEEZE_RISK"
            flow_conf = "LOW"
        elif live_oi_delta_pct > 0.35 and d_iv < -0.35:
            # Active customer overwriting -> Dealers Long Gamma reinforced!
            flow_bias = "DEALER_LONG_OVERWRITE"
            flow_conf = "HIGH"
        else:
            flow_conf = "HIGH" if abs(d_iv) < 1.2 else "MEDIUM"

    # 2. 90-day Z-score of gex_to_vol_pct
    gex_vals = [float(x.get("gexToVolPct", 0.0)) for x in daily_list if "gexToVolPct" in x]
    z_score: float | None = None
    if len(gex_vals) >= 5:
        mean_g = sum(gex_vals) / len(gex_vals)
        var_g = sum((v - mean_g) ** 2 for v in gex_vals) / max(1, len(gex_vals) - 1)
        sd_g = math.sqrt(var_g)
        if sd_g > 1e-6:
            z_score = round(clamp((gex_to_vol_pct - mean_g) / sd_g, -4.0, 4.0), 2)

    # Update rolling buffers in-place (capped at 18 intraday = 6h, 90 daily = 90d -> < 20 KB)
    intraday_list.append(
        {
            "ts": now_ms,
            "liveOi": round(live_oi_coins, 2),
            "ivFront": round(atm_iv_front, 2),
        }
    )
    history.setdefault("intraday", {})[symbol] = intraday_list[-18:]

    today_key = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    if daily_list and daily_list[-1].get("date") == today_key:
        daily_list[-1] = {"date": today_key, "gexToVolPct": round(gex_to_vol_pct, 4)}
    else:
        daily_list.append({"date": today_key, "gexToVolPct": round(gex_to_vol_pct, 4)})
    history.setdefault("dailyGex", {})[symbol] = daily_list[-90:]

    return (live_oi_delta_pct, flow_conf, flow_bias, z_score)


def collect_asset_options(
    symbol: str,
    now_ms: int,
    db_usdc_rows: list[dict[str, Any]],
    perp_telemetry: dict[str, dict[str, float]],
    history: dict[str, Any],
) -> dict[str, Any]:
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
        "okx_opt": f"{okx_base}/opt-summary?uly={symbol}-USD",
        "okx_oi": f"{okx_base}/open-interest?instType=OPTION&uly={symbol}-USD",
    }

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = {k: pool.submit(fetch_json, u) for k, u in urls.items()}
        bybit_fut = pool.submit(fetch_bybit_option_tickers, symbol)
        h4_fut = pool.submit(fetch_spot_klines, symbol, "4h", 260)
        d1_fut = pool.submit(fetch_spot_klines, symbol, "1d", 70)
        raw = {k: f.result() for k, f in futs.items()}
        bybit_rows = bybit_fut.result()
        spot_4h = h4_fut.result()
        daily_spot = d1_fut.result()

    spot_price = spot_4h[-1]["close"] if spot_4h else (daily_spot[-1]["close"] if daily_spot else 0.0)
    spot_vol_24h = sum(c.get("quoteVol", 0.0) for c in spot_4h[-6:]) if len(spot_4h) >= 6 else 0.0
    perp_vol_24h = perp_telemetry.get(symbol, {}).get("perpVol24hUsd", 0.0)
    underlying_vol_24h = max(
        spot_vol_24h + perp_vol_24h,
        8_000_000_000.0 if symbol == "BTC" else 3_500_000_000.0,
    )

    # Accumulator per canonical (expiryDate, strike, optType):
    # Separate Deribit (T-8H) vs Live T-0 (Bybit + OKX) OI, plus OI-weighted IV & Forward F(T)
    chain_acc: dict[tuple[str, float, str], dict[str, Any]] = {}
    venues_seen: set[str] = set()
    underlyings_near: list[tuple[int, float]] = []

    def upsert_leg(
        parsed: dict[str, Any],
        oi_coins: float,
        iv_pct: float,
        fwd_px: float,
        is_live_venue: bool,
    ) -> None:
        exp_ts = int(parsed["expiryTs"])
        if exp_ts <= now_ms + 10 * 60_000:
            return
        if oi_coins <= 0 and iv_pct <= 0:
            return
        venues_seen.add(parsed["venue"])
        if fwd_px > 0:
            underlyings_near.append((exp_ts, fwd_px))
        key = (parsed["expiryDate"], parsed["strike"], parsed["optType"])
        rec = chain_acc.get(key)
        w = oi_coins if oi_coins > 0 else 0.05
        if rec is None:
            chain_acc[key] = {
                "expiryDate": parsed["expiryDate"],
                "expiryCode": parsed["expiryCode"],
                "expiryTs": exp_ts,
                "strike": parsed["strike"],
                "optType": parsed["optType"],
                "deribitOi": 0.0 if is_live_venue else max(0.0, oi_coins),
                "liveOi": max(0.0, oi_coins) if is_live_venue else 0.0,
                "ivWeightSum": (iv_pct * w) if iv_pct > 0 else 0.0,
                "ivWeight": w if iv_pct > 0 else 0.0,
                "fwdWeightSum": (fwd_px * w) if fwd_px > 0 else 0.0,
                "fwdWeight": w if fwd_px > 0 else 0.0,
            }
        else:
            if is_live_venue:
                rec["liveOi"] += max(0.0, oi_coins)
            else:
                rec["deribitOi"] += max(0.0, oi_coins)
            if iv_pct > 0:
                rec["ivWeightSum"] += iv_pct * w
                rec["ivWeight"] += w
            if fwd_px > 0:
                rec["fwdWeightSum"] += fwd_px * w
                rec["fwdWeight"] += w

    # 1. Deribit Inverse book
    for row in (raw.get("db_book") or {}).get("result") or []:
        parsed = parse_deribit_instrument(str(row.get("instrument_name") or ""))
        if not parsed or parsed["symbol"] != symbol:
            continue
        upsert_leg(
            parsed,
            float(row.get("open_interest") or 0.0),
            normalize_iv_pct(float(row.get("mark_iv") or 0.0)),
            float(row.get("underlying_price") or 0.0),
            is_live_venue=False,
        )

    # 2. Deribit Linear USDC book (shared bulk response filtered by BTC_USDC / ETH_USDC)
    for row in db_usdc_rows:
        parsed = parse_deribit_instrument(str(row.get("instrument_name") or ""))
        if not parsed or parsed["symbol"] != symbol:
            continue
        upsert_leg(
            parsed,
            float(row.get("open_interest") or 0.0),
            normalize_iv_pct(float(row.get("mark_iv") or 0.0)),
            float(row.get("underlying_price") or 0.0),
            is_live_venue=False,
        )

    # 3. OKX Option V5: join exact instId OI first so BTC-USD and BTC-USD_UM never overwrite each other!
    okx_oi_by_inst: dict[str, float] = {}
    for row in (raw.get("okx_oi") or {}).get("data") or []:
        inst_id = str(row.get("instId") or "").strip().upper()
        if inst_id:
            try:
                okx_oi_by_inst[inst_id] = max(0.0, float(row.get("oiCcy") or 0.0))
            except (ValueError, TypeError):
                continue

    seen_okx_insts: set[str] = set()
    for row in (raw.get("okx_opt") or {}).get("data") or []:
        inst_id = str(row.get("instId") or "").strip().upper()
        parsed = parse_okx_instrument(inst_id)
        if not parsed or parsed["symbol"] != symbol:
            continue
        seen_okx_insts.add(inst_id)
        try:
            iv_pct = normalize_iv_pct(float(row.get("markVol") or 0.0))
            fwd_px = float(row.get("fwdPx") or 0.0)
        except (ValueError, TypeError):
            continue
        upsert_leg(parsed, okx_oi_by_inst.get(inst_id, 0.0), iv_pct, fwd_px, is_live_venue=True)

    for inst_id, oi_ccy in okx_oi_by_inst.items():
        if inst_id in seen_okx_insts or oi_ccy <= 0:
            continue
        parsed = parse_okx_instrument(inst_id)
        if parsed and parsed["symbol"] == symbol:
            upsert_leg(parsed, oi_ccy, 0.0, 0.0, is_live_venue=True)

    # 4. Bybit Option V5 (real-time T-0 openInterest in coin units + decimal markIv)
    for row in bybit_rows:
        parsed = parse_bybit_instrument(str(row.get("symbol") or ""))
        if not parsed or parsed["symbol"] != symbol:
            continue
        try:
            oi_coins = float(row.get("openInterest") or 0.0)
            iv_pct = normalize_iv_pct(float(row.get("markIv") or 0.0))
            fwd_px = float(row.get("underlyingPrice") or row.get("indexPrice") or 0.0)
        except (ValueError, TypeError):
            continue
        upsert_leg(parsed, oi_coins, iv_pct, fwd_px, is_live_venue=True)

    if spot_price <= 0 and underlyings_near:
        underlyings_near.sort(key=lambda x: x[0])
        spot_price = underlyings_near[0][1]

    # Build per-expiry median/weighted forward curve F(T) so even strikes missing fwdPx get exact expiry forward
    expiry_fwd_acc: dict[str, list[float]] = {}
    for rec in chain_acc.values():
        if rec["fwdWeight"] > 0:
            expiry_fwd_acc.setdefault(rec["expiryDate"], []).append(
                rec["fwdWeightSum"] / rec["fwdWeight"]
            )
    expiry_forward_map: dict[str, float] = {
        exp_d: (sum(vals) / len(vals)) for exp_d, vals in expiry_fwd_acc.items() if vals
    }

    # 5. Enrich every contract with Unified Forward-Matched Black-76 Greeks
    contracts_list: list[dict[str, Any]] = []
    spot_sq_01 = spot_price * spot_price * 0.01
    total_deribit_oi = 0.0
    total_live_oi = 0.0

    for rec in chain_acc.values():
        oi_total = rec["deribitOi"] + rec["liveOi"]
        total_deribit_oi += rec["deribitOi"]
        total_live_oi += rec["liveOi"]
        dte_days = max(0.01, (rec["expiryTs"] - now_ms) / 86_400_000.0)
        dte_years = dte_days / 365.0
        iv_pct = (rec["ivWeightSum"] / rec["ivWeight"]) if rec["ivWeight"] > 0 else 0.0
        fwd = (
            (rec["fwdWeightSum"] / rec["fwdWeight"])
            if rec["fwdWeight"] > 0
            else expiry_forward_map.get(rec["expiryDate"], spot_price)
        )
        if fwd <= 0:
            fwd = spot_price

        greeks = b76_full_greeks(
            fwd,
            rec["strike"],
            dte_years,
            iv_pct if iv_pct > 0 else 60.0,
            rec["optType"],
            spot_price,
            oi_total,
        )
        gex_abs = oi_total * greeks["gamma"] * spot_sq_01
        call_gex = gex_abs if rec["optType"] == "C" else 0.0
        put_gex = -gex_abs if rec["optType"] == "P" else 0.0

        contracts_list.append(
            {
                "expiryDate": rec["expiryDate"],
                "expiryCode": rec["expiryCode"],
                "expiryTs": rec["expiryTs"],
                "strike": rec["strike"],
                "optType": rec["optType"],
                "oiCoins": oi_total,
                "liveOiCoins": rec["liveOi"],
                "ivPct": iv_pct,
                "fwdPx": fwd,
                "dteDays": dte_days,
                "dteYears": dte_years,
                "delta": greeks["delta"],
                "gamma": greeks["gamma"],
                "callGexUsd": call_gex,
                "putGexUsd": put_gex,
                "netGexUsd": call_gex + put_gex,
                "vannaUsd": greeks["vannaUsd"],
                "charmUsdPerDay": greeks["charmUsdPerDay"],
            }
        )

    # 6. Aggregate Macro + Local (±5%, <=7 DTE) GEX, Gamma Cliff (<48H), Vanna & Charm
    all_strikes_map: dict[float, dict[str, float]] = {}
    by_expiry: dict[str, list[dict[str, Any]]] = {}
    total_call_oi = 0.0
    total_put_oi = 0.0
    total_call_gex = 0.0
    total_put_gex = 0.0
    local_net_gex = 0.0
    abs_gex_all = 0.0
    abs_gex_48h = 0.0
    net_vanna_active = 0.0
    net_charm_active = 0.0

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
                "vannaUsd": 0.0,
                "charmUsdPerDay": 0.0,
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
        row["vannaUsd"] += c["vannaUsd"]
        row["charmUsdPerDay"] += c["charmUsdPerDay"]

        total_call_gex += c["callGexUsd"]
        total_put_gex += c["putGexUsd"]
        g_abs = abs(c["netGexUsd"])
        abs_gex_all += g_abs
        if c["dteDays"] <= 2.0:
            abs_gex_48h += g_abs
        if spot_price > 0 and abs(s - spot_price) / spot_price <= 0.05 and c["dteDays"] <= 7.5:
            local_net_gex += c["netGexUsd"]
        if spot_price > 0 and abs(s - spot_price) / spot_price <= 0.18:
            net_vanna_active += c["vannaUsd"]
            net_charm_active += c["charmUsdPerDay"]

    net_gex_usd = total_call_gex + total_put_gex
    gamma_cliff_48h_pct = (
        round((abs_gex_48h / abs_gex_all) * 100.0, 1) if abs_gex_all > 0 else 0.0
    )
    gex_to_vol_pct = (net_gex_usd / max(1.0, underlying_vol_24h)) * 100.0
    gamma_threshold = round(
        clamp(
            underlying_vol_24h * 0.0012,
            6_000_000.0 if symbol == "BTC" else 2_000_000.0,
            35_000_000.0 if symbol == "BTC" else 14_000_000.0,
        )
    )
    if net_gex_usd > gamma_threshold:
        gamma_regime = "POSITIVE_GAMMA"
    elif net_gex_usd < -gamma_threshold:
        gamma_regime = "NEGATIVE_GAMMA"
    else:
        gamma_regime = "NEUTRAL_GAMMA"

    zero_gamma_flip, zero_gamma_roots = find_zero_gamma_roots(contracts_list, spot_price)
    pcr_all = round(total_put_oi / max(1e-6, total_call_oi), 2) if total_call_oi > 0 else 1.0

    # 7. Per-Expiry Summaries, Term Structure, 25D Skew & 25D Butterfly
    expiry_metas: list[dict[str, Any]] = []
    atm_iv_points: list[tuple[float, float]] = []
    front_iv_points: list[tuple[float, float]] = []
    skew_points: list[tuple[float, float]] = []
    bf25_points: list[tuple[float, float]] = []
    term_curve: list[dict[str, Any]] = []

    for exp_date, exp_contracts in sorted(by_expiry.items(), key=lambda kv: kv[0]):
        exp_ts = exp_contracts[0]["expiryTs"]
        exp_code = exp_contracts[0]["expiryCode"]
        dte_days = max(0.01, (exp_ts - now_ms) / 86_400_000.0)
        dt_utc = datetime.fromtimestamp(exp_ts / 1000.0, tz=timezone.utc)
        exp_fwd = round(expiry_forward_map.get(exp_date, spot_price), 2)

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
                    "vannaUsd": 0.0,
                    "charmUsdPerDay": 0.0,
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
            r["vannaUsd"] += c["vannaUsd"]
            r["charmUsdPerDay"] += c["charmUsdPerDay"]

        valid_iv_c = [c for c in exp_contracts if c["ivPct"] > 0]
        atm_iv: float | None = None
        if valid_iv_c:
            ref_fwd = exp_fwd if exp_fwd > 0 else spot_price
            valid_iv_c.sort(key=lambda c: abs(c["strike"] - ref_fwd))
            nearest_strike = valid_iv_c[0]["strike"]
            atm_candidates = [
                c["ivPct"] for c in valid_iv_c if abs(c["strike"] - nearest_strike) < 1e-6
            ]
            atm_iv = sum(atm_candidates) / len(atm_candidates)

        if atm_iv and atm_iv > 0 and (c_oi_e + p_oi_e) > 0:
            if dte_days >= 0.25:
                front_iv_points.append((dte_days, atm_iv))
            if dte_days >= 0.6:
                atm_iv_points.append((dte_days, atm_iv))
                if len(term_curve) < 10 and dte_days <= 190:
                    term_curve.append(
                        {
                            "expiryCode": exp_code,
                            "dteDays": round(dte_days, 1),
                            "atmIv": round(atm_iv, 2),
                            "forwardPrice": exp_fwd,
                        }
                    )

        if dte_days >= 0.6:
            c25 = interpolate_25d_iv(exp_contracts, "C")
            p25 = interpolate_25d_iv(exp_contracts, "P")
            if c25 is not None and p25 is not None:
                skew_points.append((dte_days, p25 - c25))
                if atm_iv and atm_iv > 0:
                    bf25_points.append((dte_days, 0.5 * (p25 + c25) - atm_iv))

        max_pain_e = compute_max_pain(list(strike_map_e.values()), spot_price)
        c_walls_e = top_walls(strike_map_e, "C", 2)
        p_walls_e = top_walls(strike_map_e, "P", 2)
        keep_e = (
            {max_pain_e}
            | {float(w["strike"]) for w in c_walls_e}
            | {float(w["strike"]) for w in p_walls_e}
        )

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
                    "forwardPrice": exp_fwd,
                    "maxPain": round(max_pain_e, 2) if max_pain_e % 1 else int(max_pain_e),
                    "totalCallOiCoins": round(c_oi_e, 2),
                    "totalPutOiCoins": round(p_oi_e, 2),
                    "totalOiUsd": round((c_oi_e + p_oi_e) * spot_price),
                    "putCallOiRatio": round(p_oi_e / max(1e-6, c_oi_e), 2) if c_oi_e > 0 else 1.0,
                    "atmIv": round(atm_iv, 2) if atm_iv else None,
                    "callWalls": c_walls_e,
                    "putWalls": p_walls_e,
                    "strikes": select_chart_strikes(strike_map_e, spot_price, keep_e, 22),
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
        "forwardPrice": round(spot_price, 2),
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

    # 8. DVOL 1Y Rank + Yang-Zhang OHLC Realized Volatility (08:00 UTC aligned!)
    dvol_1d_pts = ((raw.get("db_dvol_1d") or {}).get("result") or {}).get("data") or []
    dvol_1h_pts = ((raw.get("db_dvol_1h") or {}).get("result") or {}).get("data") or []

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
    dvol_24h_ago = 0.0
    if dvol_1h_pts:
        try:
            live_dvol = float(dvol_1h_pts[-1][4])
            idx_24 = max(0, len(dvol_1h_pts) - 25)
            dvol_24h_ago = float(dvol_1h_pts[idx_24][4])
        except (ValueError, TypeError, IndexError):
            live_dvol = 0.0
    if live_dvol <= 0 and dvol_closes_1y:
        live_dvol = dvol_closes_1y[-1][1]
        if len(dvol_closes_1y) >= 2:
            dvol_24h_ago = dvol_closes_1y[-2][1]

    iv_7d = interpolate_by_dte(atm_iv_points, 7.0) or live_dvol
    iv_30d = interpolate_by_dte(atm_iv_points, 30.0) or live_dvol
    if live_dvol <= 0:
        live_dvol = iv_30d
    dvol_change_24h = round(live_dvol - dvol_24h_ago, 2) if dvol_24h_ago > 0 else 0.0

    # Front-end Event Jump & 1-Sigma 24h Implied Band
    iv_front_1d = interpolate_by_dte(front_iv_points, 1.5) if front_iv_points else live_dvol
    implied_1sigma_24h = round((iv_front_1d if iv_front_1d > 0 else live_dvol) / math.sqrt(365.0), 2)
    var_7 = (iv_7d * iv_7d) * 7.0
    var_1 = (iv_front_1d * iv_front_1d) * 1.0
    fwd_vol_1d_7d = (
        round(math.sqrt(max(0.0, (var_7 - var_1) / 6.0)), 2) if var_7 > var_1 else round(iv_7d, 2)
    )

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

    # Yang-Zhang OHLC RV aligned to 08:00 UTC options settlement (fallback completed 00:00 UTC daily)
    settlement_bars = aggregate_4h_to_settlement_daily(spot_4h, now_ms, anchor_hour_utc=8)
    completed_utc_d1 = (
        daily_spot[:-1]
        if (daily_spot and now_ms - int(daily_spot[-1]["ts"]) < 23 * 3_600_000)
        else daily_spot
    )
    rv_bars = settlement_bars if len(settlement_bars) >= 32 else completed_utc_d1

    rv_7d = compute_yang_zhang_rv_window(rv_bars, 7) or live_dvol
    rv_14d = compute_yang_zhang_rv_window(rv_bars, 14) or rv_7d
    rv_30d = compute_yang_zhang_rv_window(rv_bars, 30) or rv_14d

    yz_by_day = compute_rolling_yz_by_date(completed_utc_d1, window=14)
    vol_series_30d: list[dict[str, Any]] = []
    recent_30_dvol = dvol_closes_1y[-30:]
    last_rv_seen = rv_30d
    for idx, (ts, dv_val) in enumerate(recent_30_dvol):
        dt_obj = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
        dt_k = dt_obj.strftime("%Y-%m-%d")
        date_lbl = dt_obj.strftime("%d/%m")
        rv_val = yz_by_day.get(dt_k) or last_rv_seen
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
    vrp_var_pts = (
        round(((live_dvol * live_dvol) - (rv_30d * rv_30d)) / (2.0 * live_dvol), 2)
        if live_dvol > 0
        else vrp_now
    )

    term_spread = round(iv_7d - iv_30d, 2)
    term_thresh = round(max(1.5, 0.03 * iv_30d), 2)
    if term_spread > term_thresh:
        term_state = "BACKWARDATION"
    elif term_spread < -term_thresh:
        term_state = "CONTANGO"
    else:
        term_state = "FLAT"

    skew_7d = round(interpolate_by_dte(skew_points, 7.0), 2) if skew_points else 0.0
    skew_30d = round(interpolate_by_dte(skew_points, 30.0), 2) if skew_points else 0.0
    bf25_7d = round(interpolate_by_dte(bf25_points, 7.0), 2) if bf25_points else 0.0
    ref_skew = 0.6 * skew_7d + 0.4 * skew_30d
    if ref_skew >= 2.5:
        skew_sentiment = "PUT_FEAR_HEDGE"
    elif ref_skew <= -2.5:
        skew_sentiment = "CALL_FOMO"
    else:
        skew_sentiment = "BALANCED"

    total_oi_coins = total_deribit_oi + total_live_oi
    live_oi_share_pct = (
        round((total_live_oi / total_oi_coins) * 100.0, 1) if total_oi_coins > 0 else 0.0
    )
    live_oi_delta_pct, flow_conf, flow_bias, gex_z90 = evaluate_history_flow_and_zscore(
        history,
        symbol,
        now_ms,
        total_live_oi,
        iv_front_1d if iv_front_1d > 0 else iv_7d,
        gex_to_vol_pct,
    )

    c_walls_all = top_walls(all_strikes_map, "C", 2)
    p_walls_all = top_walls(all_strikes_map, "P", 2)
    keep_all = (
        {float(nearest_summary["maxPain"]), float(monthly_summary["maxPain"])}
        | {float(w["strike"]) for w in c_walls_all}
        | {float(w["strike"]) for w in p_walls_all}
    )
    if zero_gamma_flip and all_strikes_map:
        closest_zg = min(all_strikes_map.keys(), key=lambda k: abs(k - zero_gamma_flip))
        keep_all.add(closest_zg)

    venue_order = ["Deribit-Inverse", "Deribit-USDC", "Bybit", "OKX"]
    active_venues = [v for v in venue_order if v in venues_seen]

    return {
        "symbol": symbol,
        "spotPrice": round(spot_price, 2),
        "venues": active_venues,
        "liveVenueOiSharePct": live_oi_share_pct,
        "liveOiDelta1hPct": live_oi_delta_pct,
        "flowConfidence": flow_conf,
        "dealerFlowBias": flow_bias,
        "dvol30d": round(live_dvol, 2),
        "dvolChange24h": dvol_change_24h,
        "ivRank1y": round(iv_rank_1y, 1),
        "ivPercentile1y": round(iv_pct_1y, 1),
        "dvolMin1y": round(dvol_min_1y, 2),
        "dvolMax1y": round(dvol_max_1y, 2),
        "rv7d": round(rv_7d, 2),
        "rv14d": round(rv_14d, 2),
        "rv30d": round(rv_30d, 2),
        "vrp": vrp_now,
        "vrpVarPts": vrp_var_pts,
        "implied1Sigma24hPct": implied_1sigma_24h,
        "forwardVol1d7d": fwd_vol_1d_7d,
        "iv7d": round(iv_7d, 2),
        "iv30d": round(iv_30d, 2),
        "termStructure": term_state,
        "termSpread": term_spread,
        "termAdaptiveThreshold": term_thresh,
        "termCurve": term_curve,
        "skew25d7d": skew_7d,
        "skew25d30d": skew_30d,
        "butterfly25d7d": bf25_7d,
        "skewSentiment": skew_sentiment,
        "netGexUsd": round(net_gex_usd),
        "callGexUsd": round(total_call_gex),
        "putGexUsd": round(total_put_gex),
        "localNetGexUsd": round(local_net_gex),
        "gammaCliff48hPct": gamma_cliff_48h_pct,
        "netVannaUsd": round(net_vanna_active),
        "netCharmUsdPerDay": round(net_charm_active),
        "gexToVolPct": round(gex_to_vol_pct, 4),
        "gexZScore90d": gex_z90,
        "gammaRegime": gamma_regime,
        "gammaThresholdUsd": gamma_threshold,
        "zeroGammaFlip": zero_gamma_flip,
        "zeroGammaRoots": zero_gamma_roots,
        "totalCallOiCoins": round(total_call_oi, 2),
        "totalPutOiCoins": round(total_put_oi, 2),
        "totalOiUsd": round((total_call_oi + total_put_oi) * spot_price),
        "putCallOiRatio": pcr_all,
        "nearestExpiry": nearest_summary,
        "monthlyExpiry": monthly_summary,
        "callWallsAll": c_walls_all,
        "putWallsAll": p_walls_all,
        "strikesAll": select_chart_strikes(all_strikes_map, spot_price, keep_all, 24),
        "volSeries30d": vol_series_30d,
    }


def percentile_rank(history: list[float], current: float) -> float:
    if len(history) <= 1:
        return 50.0
    below = sum(1 for x in history if x < current)
    equal = sum(1 for x in history if abs(x - current) <= 1e-12)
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
        out.append(((2.0 * mult * sd) / mean) * 100.0)
    return out


def atr14_pct_series(candles: list[dict[str, float]], period: int = 14) -> list[float]:
    if len(candles) < period + 1:
        return []
    trs: list[float] = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        prev_c = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    if len(trs) < period:
        return []
    atr = sum(trs[:period]) / period
    out: list[float] = []
    if candles[period]["close"] > 0:
        out.append((atr / candles[period]["close"]) * 100.0)
    for idx in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[idx]) / period
        c_px = candles[idx + 1]["close"]
        if c_px > 0:
            out.append((atr / c_px) * 100.0)
    return out


def compute_ema(closes: list[float], period: int = 20) -> float:
    if not closes:
        return 0.0
    if len(closes) < period:
        return closes[-1]
    k = 2.0 / (period + 1.0)
    ema = sum(closes[:period]) / period
    for px in closes[period:]:
        ema = px * k + ema * (1.0 - k)
    return ema


def fetch_top_cex_universe(
    perp_telemetry: dict[str, dict[str, float]], limit: int = 95
) -> list[dict[str, Any]]:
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
            perp = perp_telemetry.get(base)
            perp_oi = perp["oiUsd"] if perp else 0.0
            # Filter out illiquid spot-only dead coins: require active Perp OI >= $1.5M when perp_telemetry is loaded
            if perp_telemetry and perp_oi < 1_500_000:
                continue
            if px > 0 and qvol >= 500_000:
                candidates.append(
                    {
                        "symbol": base,
                        "price": px,
                        "volume24hUsd": qvol,
                        "change24hPct": chg,
                        "isPerpTradable": perp_oi >= 1_500_000,
                        "perpOiUsd": perp_oi,
                        "funding8hPct": perp["funding8hPct"] if perp else None,
                    }
                )

    candidates.sort(key=lambda x: x["volume24hUsd"] + x["perpOiUsd"], reverse=True)
    return candidates[:limit]


def evaluate_coin_squeeze(item: dict[str, Any], now_ms: int) -> dict[str, Any] | None:
    sym = item["symbol"]
    candles_1d = fetch_spot_klines(sym, "1d", 62)
    if len(candles_1d) < 35:
        return None
    candles_4h = fetch_spot_klines(sym, "4h", 205)

    bar_1d_ms = 86_400_000
    bar_4h_ms = 4 * 3_600_000
    completed_1d = (
        candles_1d[:-1]
        if (now_ms - int(candles_1d[-1]["ts"]) < bar_1d_ms - 120_000 and len(candles_1d) >= 36)
        else candles_1d
    )
    completed_4h = (
        candles_4h[:-1]
        if (candles_4h and now_ms - int(candles_4h[-1]["ts"]) < bar_4h_ms - 60_000 and len(candles_4h) >= 46)
        else candles_4h
    )

    closes_1d = [c["close"] for c in completed_1d]
    price = item["price"] if item["price"] > 0 else candles_1d[-1]["close"]

    bb_1d_all = bb_width_series(closes_1d, 20, 2.0)
    if len(bb_1d_all) < 15:
        return None
    bb_1d_win = bb_1d_all[-30:]
    bb_1d_now = bb_1d_win[-1]
    bb_1d_rank = percentile_rank(bb_1d_win, bb_1d_now)

    atr_4h_now = 0.0
    ema20_4h_val = price
    if len(completed_4h) >= 45:
        closes_4h = [c["close"] for c in completed_4h]
        bb_4h_all = bb_width_series(closes_4h, 20, 2.0)
        bb_4h_win = bb_4h_all[-180:] if bb_4h_all else [bb_1d_now]
        bb_4h_now = bb_4h_win[-1]
        bb_4h_rank = percentile_rank(bb_4h_win, bb_4h_now)
        atr4_series = atr14_pct_series(completed_4h, 14)
        atr_4h_now = atr4_series[-1] if atr4_series else (bb_4h_now * 0.25)
        ema20_4h_val = compute_ema(closes_4h, 20)
    else:
        bb_4h_now = bb_1d_now * 0.45
        bb_4h_rank = bb_1d_rank

    bb_pct_rank = round(0.5 * bb_1d_rank + 0.5 * bb_4h_rank, 1)

    atr_all = atr14_pct_series(completed_1d, 14)
    if len(atr_all) < 10:
        return None
    atr_win = atr_all[-30:]
    atr_now = atr_win[-1]
    atr_mean_30 = sum(atr_win) / len(atr_win)
    atr_ratio_30d = round(atr_now / max(1e-6, atr_mean_30), 2)
    atr_rank = round(percentile_rank(atr_win, atr_now), 1)
    if atr_4h_now <= 0:
        atr_4h_now = atr_now * 0.42

    recent_7_completed = completed_1d[-7:]
    ranges_7 = [
        ((c["high"] - c["low"]) / max(1e-12, c["low"])) * 100.0 for c in recent_7_completed
    ]
    is_nr7 = bool(len(ranges_7) == 7 and ranges_7[-1] <= min(ranges_7) + 1e-9)

    box_bars = completed_4h[-42:] if len(completed_4h) >= 42 else recent_7_completed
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

    vols_20 = [c.get("quoteVol", 0.0) for c in completed_1d[-20:] if c.get("quoteVol", 0.0) > 0]
    avg_vol_20 = (sum(vols_20) / len(vols_20)) if vols_20 else float(item["volume24hUsd"])
    vol_ratio_20d = round(float(item["volume24hUsd"]) / max(1.0, avg_vol_20), 2)

    is_tight = bool(bb_pct_rank <= 15.0 and atr_rank <= 25.0)
    if is_tight:
        status = "TIGHT_SQUEEZE"
    elif bb_pct_rank <= 30.0 and (atr_rank <= 35.0 or is_nr7):
        status = "COMPRESSING"
    else:
        status = "NORMAL"

    perp_oi = float(item.get("perpOiUsd") or 0.0)
    compression_pts = clamp(100.0 - (bb_pct_rank * 0.65 + atr_rank * 0.35), 0.0, 100.0)
    liq_bonus = min(14.0, math.log10(max(1.0, perp_oi / 1_000_000.0)) * 6.0) if perp_oi >= 1_500_000 else -12.0
    vol_health = 6.0 if vol_ratio_20d >= 0.55 else -8.0
    nr7_bonus = 7.0 if is_nr7 else 0.0
    coil_energy = round(clamp(compression_pts * 0.78 + liq_bonus + vol_health + nr7_bonus, 0.0, 100.0), 1)

    fund_val = item.get("funding8hPct")
    return {
        "symbol": sym,
        "price": round_price(price),
        "change24hPct": round(float(item["change24hPct"]), 2),
        "volume24hUsd": round(float(item["volume24hUsd"])),
        "isPerpTradable": bool(item.get("isPerpTradable", perp_oi >= 1_500_000)),
        "perpOiUsd": round(perp_oi),
        "funding8hPct": round(float(fund_val), 4) if fund_val is not None else None,
        "bbWidth4h": round(bb_4h_now, 2),
        "bbWidth1d": round(bb_1d_now, 2),
        "bbWidth4hRank": round(bb_4h_rank, 1),
        "bbWidth1dRank": round(bb_1d_rank, 1),
        "bbWidthPctRank": bb_pct_rank,
        "atr14Pct": round(atr_now, 2),
        "atrPctRank": atr_rank,
        "atrRatio30d": atr_ratio_30d,
        "atr4hPct": round(atr_4h_now, 2),
        "ema20_4h": round_price(ema20_4h_val),
        "volumeRatio20d": vol_ratio_20d,
        "coilEnergyScore": coil_energy,
        "boxHigh": round_price(box_high),
        "boxLow": round_price(box_low),
        "boxRangePct": round(box_range_pct, 2),
        "positionInBoxPct": round(pos_in_box, 1),
        "distToBreakoutPct": round(dist_pct, 2),
        "nearestEdge": nearest_edge,
        "isNr7": is_nr7,
        "isTightSqueeze": is_tight,
        "status": status,
    }


def collect_vol_squeeze_radar(
    perp_telemetry: dict[str, dict[str, float]], top_limit: int, now_ms: int
) -> tuple[int, list[dict[str, Any]]]:
    universe = fetch_top_cex_universe(perp_telemetry, limit=top_limit)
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
            -r["coilEnergyScore"],
            r["bbWidthPctRank"],
        )
    )
    return (len(results), results[:26])


def is_us_dst(dt_utc: datetime) -> bool:
    """US Daylight Saving Time: 2nd Sunday in March 07:00 UTC to 1st Sunday in Nov 06:00 UTC."""
    year = dt_utc.year
    mar1 = datetime(year, 3, 1, tzinfo=timezone.utc)
    days_to_sun = (6 - mar1.weekday()) % 7
    dst_start = datetime(year, 3, 1 + days_to_sun + 7, 7, 0, tzinfo=timezone.utc)
    nov1 = datetime(year, 11, 1, tzinfo=timezone.utc)
    days_to_nov_sun = (6 - nov1.weekday()) % 7
    dst_end = datetime(year, 11, 1 + days_to_nov_sun, 6, 0, tzinfo=timezone.utc)
    return dst_start <= dt_utc < dst_end


def compute_dual_settlement_hours(now_ms: int) -> tuple[float, float]:
    """
    Pure-math countdown hours to:
    1) Next Friday 08:00 UTC major crypto options settlement (Deribit / Bybit / OKX)
    2) Next Friday 16:00 America/New_York US options close (IBIT / CME window)
    """
    dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    days_ahead = (4 - dt.weekday()) % 7
    cand_08 = datetime(dt.year, dt.month, dt.day, 8, 0, 0, tzinfo=timezone.utc) + timedelta(
        days=days_ahead
    )
    if cand_08 <= dt:
        cand_08 += timedelta(days=7)

    us_close_utc_hour = 20 if is_us_dst(dt) else 21
    cand_us = datetime(
        dt.year, dt.month, dt.day, us_close_utc_hour, 0, 0, tzinfo=timezone.utc
    ) + timedelta(days=days_ahead)
    if cand_us <= dt:
        cand_us += timedelta(days=7)
        us_close_utc_hour = 20 if is_us_dst(cand_us) else 21
        cand_us = datetime(
            cand_us.year, cand_us.month, cand_us.day, us_close_utc_hour, 0, 0, tzinfo=timezone.utc
        )

    h_08 = round(max(0.0, (cand_08 - dt).total_seconds() / 3600.0), 2)
    h_us = round(max(0.0, (cand_us - dt).total_seconds() / 3600.0), 2)
    return (h_08, h_us)


def derive_dual_bot_contract(
    btc: dict[str, Any], eth: dict[str, Any], now_ms: int
) -> tuple[str, dict[str, Any]]:
    h_fri_08, h_us_16 = compute_dual_settlement_hours(now_ms)

    # 1. Real-time T-0 IV Regime (combines BTC 65% + ETH 35% real-time IV/Skew/Term/Jump)
    blended_iv_rank = 0.65 * float(btc["ivRank1y"]) + 0.35 * float(eth["ivRank1y"])
    max_dvol_jump = max(float(btc.get("dvolChange24h", 0.0)), float(eth.get("dvolChange24h", 0.0)))
    any_backw = btc["termStructure"] == "BACKWARDATION" or eth["termStructure"] == "BACKWARDATION"

    if max_dvol_jump >= 8.0 or (any_backw and (btc["skew25d7d"] >= 5.5 or blended_iv_rank >= 80.0)):
        iv_regime = "VOL_SHOCK_PANIC"
    elif any_backw:
        iv_regime = "EVENT_BACKWARDATION"
    elif blended_iv_rank <= 28.0 and btc["vrp"] <= 6.0:
        iv_regime = "CALM_COIL"
    else:
        iv_regime = "NORMAL_CARRY"

    # 2. Structural OI/Gamma Regime (Macro + Local ±5% check)
    btc_pos = btc["gammaRegime"] == "POSITIVE_GAMMA"
    btc_neg = btc["gammaRegime"] == "NEGATIVE_GAMMA"
    eth_neg = eth["gammaRegime"] == "NEGATIVE_GAMMA"
    squeeze_override = btc.get("dealerFlowBias") == "DEALER_SHORT_SQUEEZE_RISK"

    if btc_neg or (btc["gammaRegime"] == "NEUTRAL_GAMMA" and eth_neg):
        oi_hint = "AMPLIFY_BREAKOUT"
    elif btc_pos and not squeeze_override:
        oi_hint = "PIN_RANGE"
    else:
        oi_hint = "NEUTRAL_PIVOT"

    # 3. TAB-08 Positive Gamma Pre-Expiry Veto (< 24h to Friday 08:00 UTC + positive Local ±5% GEX)
    local_pin_strong = (
        float(btc.get("localNetGexUsd", 0.0)) > 2_500_000
        or (btc_pos and float(btc.get("localNetGexUsd", 0.0)) >= 0)
    )
    pre_expiry_veto = bool(h_fri_08 <= 24.0 and local_pin_strong and not squeeze_override)

    if pre_expiry_veto:
        tab08_gate = "VETO_PRE_EXPIRY_PIN"
    elif iv_regime == "VOL_SHOCK_PANIC":
        tab08_gate = "CAUTION_VOL_SHOCK"
    elif oi_hint == "AMPLIFY_BREAKOUT" or iv_regime == "CALM_COIL":
        tab08_gate = "OPEN_ACCELERATOR"
    else:
        tab08_gate = "OPEN_CAUTIOUS"

    if iv_regime == "VOL_SHOCK_PANIC":
        playbook = "DEFENSIVE_DELEVERAGE"
    elif pre_expiry_veto or (oi_hint == "PIN_RANGE" and iv_regime == "NORMAL_CARRY"):
        playbook = "FADE_WALLS_TIGHT_TP"
    elif tab08_gate == "OPEN_ACCELERATOR":
        playbook = "FAVOR_BREAKOUT"
    else:
        playbook = "WAIT_RANGE_EDGE"

    # Legacy regimeHint preserved + upgraded with combined signals
    if oi_hint == "AMPLIFY_BREAKOUT" or iv_regime in ("VOL_SHOCK_PANIC", "EVENT_BACKWARDATION"):
        legacy_hint = "VOL_EXPANSION"
    elif oi_hint == "PIN_RANGE":
        legacy_hint = "PIN_FADE"
    else:
        legacy_hint = "TRANSITION"

    return (
        legacy_hint,
        {
            "ivRegimeHint": iv_regime,
            "oiGammaHint": oi_hint,
            "tab08BreakoutGate": tab08_gate,
            "preExpiryPinVeto": pre_expiry_veto,
            "playbookAction": playbook,
            "hoursToFriday08Utc": h_fri_08,
            "hoursToUs16Et": h_us_16,
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect GOAT Options & Volatility Lab V2 JSON feed.")
    parser.add_argument("--out-dir", required=True, help="Output directory for options-vol.json")
    parser.add_argument("--top-coins", type=int, default=95, help="Number of top Perp CEX coins to scan")
    parser.add_argument(
        "--history-url",
        default=os.environ.get("OPTIONS_HISTORY_URL", DEFAULT_HISTORY_URL),
        help="Remote URL of rolling options-history.json",
    )
    args = parser.parse_args()

    t0 = time.time()
    now_ms = int(t0 * 1000)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print("[options-vol-v2] Loading rolling 90D history, Deribit USDC book & Perp OI telemetry...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        hist_fut = pool.submit(load_rolling_history, out_dir, args.history_url)
        usdc_fut = pool.submit(
            fetch_json,
            "https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=USDC&kind=option",
            10,
            1,
        )
        perp_fut = pool.submit(fetch_perp_telemetry_map)
        history = hist_fut.result()
        db_usdc_rows = (usdc_fut.result() or {}).get("result") or []
        perp_telemetry = perp_fut.result()

    print("[options-vol-v2] Collecting BTC & ETH chains (Deribit Inv+USDC + Bybit + OKX)...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        btc_fut = pool.submit(collect_asset_options, "BTC", now_ms, db_usdc_rows, perp_telemetry, history)
        eth_fut = pool.submit(collect_asset_options, "ETH", now_ms, db_usdc_rows, perp_telemetry, history)
        btc_data = btc_fut.result()
        eth_data = eth_fut.result()

    if btc_data["spotPrice"] <= 0 or eth_data["spotPrice"] <= 0:
        raise RuntimeError("Failed to collect valid BTC/ETH options & spot telemetry.")

    print(f"[options-vol-v2] Scanning Top {args.top_coins} Perp CEX coins for 4H/1D Vol Squeeze...")
    scanned_count, squeeze_top = collect_vol_squeeze_radar(perp_telemetry, args.top_coins, now_ms)

    done_ms = int(time.time() * 1000)
    legacy_hint, bot_gate = derive_dual_bot_contract(btc_data, eth_data, done_ms)

    payload = {
        "updatedAt": done_ms,
        "source": "kronos-feed",
        "telemetryQuality": "INSTITUTIONAL",
        "sectionAsOf": {
            "chainAsOf": done_ms,
            "dvolAsOf": done_ms,
            "squeezeAsOf": done_ms,
            "deribitOiAsOf": done_ms - DERIBIT_OI_LAG_MS,
            "liveVenueOiAsOf": done_ms,
        },
        "regimeHint": legacy_hint,
        "botGate": bot_gate,
        "scannedCoinsCount": scanned_count,
        "btc": btc_data,
        "eth": eth_data,
        "volSqueezeTop": squeeze_top,
    }

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size_kb = len(encoded.encode("utf-8")) / 1024.0
    if size_kb >= 118.0:
        for asset_key in ("btc", "eth"):
            payload[asset_key]["strikesAll"] = payload[asset_key]["strikesAll"][:18]
            payload[asset_key]["nearestExpiry"]["strikes"] = payload[asset_key]["nearestExpiry"]["strikes"][:16]
            payload[asset_key]["monthlyExpiry"]["strikes"] = payload[asset_key]["monthlyExpiry"]["strikes"][:16]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        size_kb = len(encoded.encode("utf-8")) / 1024.0

    out_path = out_dir / "options-vol.json"
    tmp_path = out_dir / "options-vol.json.tmp"
    tmp_path.write_text(encoded, encoding="utf-8")
    os.replace(tmp_path, out_path)

    hist_path = out_dir / "options-history.json"
    hist_tmp = out_dir / "options-history.json.tmp"
    hist_encoded = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    hist_tmp.write_text(hist_encoded, encoding="utf-8")
    os.replace(hist_tmp, hist_path)

    elapsed = time.time() - t0
    print(
        f"[options-vol-v2] Saved {out_path} ({size_kb:.1f} KB in {elapsed:.1f}s) | "
        f"BTC=${btc_data['spotPrice']} Venues={btc_data['venues']} LiveOI={btc_data['liveVenueOiSharePct']}% "
        f"DVOL={btc_data['dvol30d']}% YZ_RV30={btc_data['rv30d']}% NetGEX=${btc_data['netGexUsd']:,} "
        f"LocalGEX=${btc_data['localNetGexUsd']:,} Cliff48h={btc_data['gammaCliff48hPct']}% | "
        f"ETH Venues={eth_data['venues']} LiveOI={eth_data['liveVenueOiSharePct']}% | "
        f"Scanned={scanned_count} SqueezeTop={len(squeeze_top)} Gate={bot_gate['tab08BreakoutGate']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
