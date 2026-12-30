#!/usr/bin/env python3
"""
GOAT Crypto Hub — TAB-03 Market Breadth, Sector RRG, RS Leaders, Pairs Z-Score & Upbit Kimchi Collector ($0/month)
Pure Python standard library implementation for fast, reliable GitHub Actions execution (< 30s).
Fetches 1D (220 bars) klines for Top 85–100 CEX spot assets, 4H (360 bars) klines for 18 fixed sector pairs,
and Upbit KRW tickers + USD/KRW FX rate for Kimchi Premium.
Outputs compact breadth-pairs.json (< 150 KB).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-BreadthPairsCollector/1.0)"
HTTP_TIMEOUT_SEC = 8

EXCLUDED_BASES = {
    "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDE", "USDP", "PYUSD", "USD1",
    "USDD", "FRAX", "LUSD", "GUSD", "RLUSD", "USD0", "USDS", "SUSDS", "SUSDE", "EURC",
    "EUR", "EURI", "AEUR", "GBP", "TRY", "BRL", "JPY", "USTC", "USDT0", "BSC-USD",
    "PAXG", "XAUT", "WBTC", "WBETH", "STETH", "WSTETH", "WEETH", "BNSOL", "CBETH",
    "CBBTC", "RETH", "WETH", "WBNB", "WSOL", "BETH", "EZETH", "JITOSOL", "MSOL",
    "XAU", "XAG", "GOLD", "SILVER", "OIL", "WTI", "BRENT", "BTCDOM", "USDG", "USDY",
    "BUIDL", "USYC", "FIGR_HELOC", "AETHUSDT", "SYRUPUSDC", "BFUSD", "RWUSD", "U",
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOG", "GOOGL", "MSTR", "COIN",
    "HOOD", "PLTR", "AMD", "NFLX", "INTC", "BABA", "SPY", "QQQ",
}

SECTOR_LABELS: dict[str, str] = {
    "BTC": "Bitcoin",
    "ETH": "Ethereum",
    "L1": "Layer 1",
    "L2": "Layer 2",
    "AI": "AI & Compute",
    "DEFI": "DeFi",
    "MEME": "Meme",
    "RWA_INFRA": "RWA / Infra",
}

SECTOR_MEMBERS: dict[str, list[str]] = {
    "BTC": ["BTC"],
    "ETH": ["ETH"],
    "L1": ["SOL", "BNB", "SUI", "XRP", "ADA", "AVAX", "TRX", "TON", "APT", "SEI"],
    "L2": ["ARB", "OP", "POL", "STRK", "IMX", "ZK", "STX", "MANTA", "METIS", "MNT"],
    "AI": ["TAO", "NEAR", "ICP", "RENDER", "FET", "WLD", "GRT", "ARKM", "VIRTUAL", "AKT"],
    "DEFI": ["AAVE", "UNI", "ENA", "LDO", "PENDLE", "CRV", "EIGEN", "JUP", "INJ", "CAKE"],
    "MEME": ["DOGE", "SHIB", "PEPE", "FLOKI", "WIF", "BONK", "PENGU", "TRUMP", "POPCAT", "PNUT"],
    "RWA_INFRA": ["LINK", "ONDO", "PYTH", "FIL", "AR", "HBAR", "QNT", "VET", "TIA", "ATOM"],
}

# Build reverse lookup for coin -> primary sector
SYMBOL_TO_SECTOR: dict[str, str] = {}
for _sec, _syms in SECTOR_MEMBERS.items():
    for _s in _syms:
        if _s not in SYMBOL_TO_SECTOR:
            SYMBOL_TO_SECTOR[_s] = _sec

FIXED_PAIRS: list[tuple[str, str, str]] = [
    ("SOL", "ETH", "L1"),
    ("SUI", "APT", "L1"),
    ("AVAX", "NEAR", "L1"),
    ("BNB", "OKB", "L1"),
    ("INJ", "SEI", "L1"),
    ("XRP", "ADA", "L1"),
    ("OP", "ARB", "L2"),
    ("STRK", "ZK", "L2"),
    ("AAVE", "UNI", "DEFI"),
    ("LDO", "EIGEN", "DEFI"),
    ("ENA", "PENDLE", "DEFI"),
    ("HYPE", "SOL", "DEFI"),
    ("TAO", "FET", "AI"),
    ("RENDER", "AKT", "AI"),
    ("DOGE", "SHIB", "MEME"),
    ("PEPE", "WIF", "MEME"),
    ("LINK", "PYTH", "RWA_INFRA"),
    ("FIL", "AR", "RWA_INFRA"),
]

UPBIT_TARGETS = [
    "BTC", "ETH", "SOL", "XRP", "DOGE", "SUI", "ADA", "AVAX", "LINK", "NEAR",
    "PEPE", "SHIB", "ARB", "OP", "TAO", "AAVE", "UNI", "SEI", "APT", "RENDER",
]


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def round_price(px: float) -> float:
    if px >= 1000:
        return round(px, 2)
    if px >= 1:
        return round(px, 4)
    if px >= 0.01:
        return round(px, 6)
    return float(f"{px:.6g}")


def fetch_json(url: str, timeout: int = HTTP_TIMEOUT_SEC, retries: int = 1) -> Any:
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            if attempt < retries:
                time.sleep(0.25 * (attempt + 1))
    return None


def fetch_top_universe(target_count: int = 92) -> dict[str, dict[str, float]]:
    """
    Returns map symbol -> {price, change24hPct, volume24hUsd}.
    Uses Binance Vision primary -> OKX fallback.
    """
    universe: dict[str, dict[str, float]] = {}

    bn = fetch_json("https://data-api.binance.vision/api/v3/ticker/24hr", timeout=10, retries=1)
    if isinstance(bn, list) and len(bn) > 50:
        rows: list[tuple[str, float, float, float]] = []
        for row in bn:
            sym_raw = str(row.get("symbol") or "")
            if not sym_raw.endswith("USDT"):
                continue
            base = sym_raw[:-4].upper()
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
            if px > 0 and qvol >= 1_000_000:
                rows.append((base, px, chg, qvol))

        rows.sort(key=lambda r: r[3], reverse=True)
        for base, px, chg, qvol in rows[:target_count]:
            universe[base] = {"price": px, "change24hPct": chg, "volume24hUsd": qvol}

    if len(universe) < 20:
        okx = fetch_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT", timeout=10, retries=1)
        if isinstance(okx, dict) and okx.get("code") == "0" and isinstance(okx.get("data"), list):
            rows_okx: list[tuple[str, float, float, float]] = []
            for row in okx["data"]:
                inst_id = str(row.get("instId") or "")
                if not inst_id.endswith("-USDT"):
                    continue
                base = inst_id[:-5].upper()
                if not base or base in EXCLUDED_BASES or not base.isalnum():
                    continue
                try:
                    px = float(row.get("last") or 0.0)
                    op = float(row.get("open24h") or 0.0)
                    qvol = float(row.get("volCcy24h") or 0.0)
                    chg = ((px - op) / op * 100.0) if op > 0 else 0.0
                except (ValueError, TypeError):
                    continue
                if px > 0 and qvol >= 500_000:
                    rows_okx.append((base, px, chg, qvol))
            rows_okx.sort(key=lambda r: r[3], reverse=True)
            for base, px, chg, qvol in rows_okx[:target_count]:
                if base not in universe:
                    universe[base] = {"price": px, "change24hPct": chg, "volume24hUsd": qvol}

    # Ensure BTC, ETH, all sector members, and all pair symbols are queued for klines
    required: set[str] = {"BTC", "ETH"}
    for syms in SECTOR_MEMBERS.values():
        required.update(syms)
    for a, b, _ in FIXED_PAIRS:
        required.add(a)
        required.add(b)
    for sym in required:
        if sym not in universe:
            universe[sym] = {"price": 0.0, "change24hPct": 0.0, "volume24hUsd": 0.0}

    return universe


def fetch_spot_klines(symbol: str, interval: str, limit: int) -> list[dict[str, float]]:
    """
    Returns oldest-first OHLC candles [{ts, open, high, low, close}].
    Binance Vision -> Gate.io -> OKX fallback chain.
    """
    bn_url = (
        f"https://data-api.binance.vision/api/v3/klines"
        f"?symbol={symbol}USDT&interval={interval}&limit={limit}"
    )
    bn = fetch_json(bn_url, timeout=7, retries=0)
    if isinstance(bn, list) and len(bn) >= 20:
        out: list[dict[str, float]] = []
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
    gt = fetch_json(gt_url, timeout=7, retries=0)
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
    okx = fetch_json(okx_url, timeout=7, retries=0)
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


def compute_ema_series(values: list[float], period: int) -> list[float]:
    if not values or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    out: list[float] = []
    if len(values) < period:
        ema = values[0]
        for v in values:
            ema = v * k + ema * (1.0 - k)
            out.append(ema)
        return out
    seed = sum(values[:period]) / period
    out.extend([seed] * period)
    ema = seed
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
        out.append(ema)
    return out


def compute_atr14(candles: list[dict[str, float]], period: int = 14) -> float:
    if len(candles) < period + 1:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < period:
        return 0.0
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr if math.isfinite(atr) else 0.0


def mean_std(values: list[float]) -> tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    m = sum(values) / n
    if n < 2:
        return m, 0.0
    var = sum((x - m) ** 2 for x in values) / n
    return m, math.sqrt(var) if var > 0 else 0.0


def pearson_corr(xs: list[float], ys: list[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 3:
        return 0.0
    x_s = xs[-n:]
    y_s = ys[-n:]
    mx = sum(x_s) / n
    my = sum(y_s) / n
    num = sum((x_s[i] - mx) * (y_s[i] - my) for i in range(n))
    vx = sum((x_s[i] - mx) ** 2 for i in range(n))
    vy = sum((y_s[i] - my) ** 2 for i in range(n))
    denom = math.sqrt(vx * vy)
    if denom <= 1e-12:
        return 0.0
    return clamp(num / denom, -1.0, 1.0)


def day_key(ts_ms: float) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def mmdd_key(date_iso: str) -> str:
    return date_iso[5:10] if len(date_iso) >= 10 else date_iso


def bucket_4h_key(ts_ms: float) -> int:
    return int(ts_ms // (4 * 3_600_000))


def compute_breadth(
    klines_1d: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
) -> dict[str, Any]:
    btc_bars = klines_1d.get("BTC") or []
    btc_closes = [b["close"] for b in btc_bars]
    btc_price = btc_closes[-1] if btc_closes else ticker_meta.get("BTC", {}).get("price", 0.0)
    btc_24h = (
        ((btc_closes[-1] - btc_closes[-2]) / btc_closes[-2]) * 100.0
        if len(btc_closes) >= 2 and btc_closes[-2] > 0
        else ticker_meta.get("BTC", {}).get("change24hPct", 0.0)
    )
    btc_7d = (
        ((btc_closes[-1] - btc_closes[-8]) / btc_closes[-8]) * 100.0
        if len(btc_closes) >= 8 and btc_closes[-8] > 0
        else 0.0
    )
    btc_14d = (
        ((btc_closes[-1] - btc_closes[-15]) / btc_closes[-15]) * 100.0
        if len(btc_closes) >= 15 and btc_closes[-15] > 0
        else 0.0
    )
    btc_ema20 = compute_ema_series(btc_closes, 20)[-1] if len(btc_closes) >= 20 else btc_price
    btc_ema50 = compute_ema_series(btc_closes, 50)[-1] if len(btc_closes) >= 50 else btc_price
    btc_ema200 = compute_ema_series(btc_closes, 200)[-1] if len(btc_closes) >= 200 else btc_price
    btc_above_20 = btc_price >= btc_ema20
    btc_above_50 = btc_price >= btc_ema50
    btc_above_200 = btc_price >= btc_ema200

    e20_tot = e20_abv = 0
    e50_tot = e50_abv = 0
    e200_tot = e200_abv = 0
    adv24 = dec24 = 0
    adv7 = dec7 = 0
    nh30 = nl30 = 0
    alt_count = 0

    for sym, bars in klines_1d.items():
        if sym == "BTC" or len(bars) < 20:
            continue
        closes = [b["close"] for b in bars]
        c_now = closes[-1]
        if c_now <= 0:
            continue
        alt_count += 1

        ema20 = compute_ema_series(closes, 20)[-1]
        e20_tot += 1
        if c_now > ema20:
            e20_abv += 1

        if len(closes) >= 50:
            ema50 = compute_ema_series(closes, 50)[-1]
            e50_tot += 1
            if c_now > ema50:
                e50_abv += 1

        if len(closes) >= 200:
            ema200 = compute_ema_series(closes, 200)[-1]
            e200_tot += 1
            if c_now > ema200:
                e200_abv += 1

        if len(closes) >= 2 and closes[-2] > 0:
            if c_now > closes[-2]:
                adv24 += 1
            elif c_now < closes[-2]:
                dec24 += 1

        if len(closes) >= 8 and closes[-8] > 0:
            if c_now > closes[-8]:
                adv7 += 1
            elif c_now < closes[-8]:
                dec7 += 1

        if len(closes) >= 30:
            prev_29 = closes[-30:-1]
            if c_now > max(prev_29):
                nh30 += 1
            elif c_now < min(prev_29):
                nl30 += 1

    pct20 = round((e20_abv / e20_tot) * 100.0, 1) if e20_tot > 0 else 50.0
    pct50 = round((e50_abv / e50_tot) * 100.0, 1) if e50_tot > 0 else pct20
    pct200 = round((e200_abv / e200_tot) * 100.0, 1) if e200_tot > 0 else pct50
    adv7_pct = (adv7 / (adv7 + dec7) * 100.0) if (adv7 + dec7) > 0 else 50.0

    score = int(round(clamp(0.40 * pct50 + 0.25 * pct200 + 0.20 * pct20 + 0.15 * adv7_pct, 0.0, 100.0)))

    if pct50 >= 60.0:
        regime = "HEALTHY_EXPANSION"
    elif pct50 < 25.0:
        regime = "BROAD_WEAKNESS"
    elif btc_above_50 and pct50 < 35.0:
        regime = "NARROW_BTC_LED"
    else:
        regime = "TRANSITION"

    return {
        "universeSize": alt_count,
        "btcPrice": round_price(btc_price),
        "btcChange24hPct": round(btc_24h, 2),
        "btcChange7dPct": round(btc_7d, 2),
        "btcChange14dPct": round(btc_14d, 2),
        "btcAboveEma20": btc_above_20,
        "btcAboveEma50": btc_above_50,
        "btcAboveEma200": btc_above_200,
        "pctAboveEma20": pct20,
        "pctAboveEma50": pct50,
        "pctAboveEma200": pct200,
        "advancing24h": adv24,
        "declining24h": dec24,
        "advDecRatio24h": round(adv24 / max(1, dec24), 2),
        "advancing7d": adv7,
        "declining7d": dec7,
        "advDecRatio7d": round(adv7 / max(1, dec7), 2),
        "newHighs30d": nh30,
        "newLows30d": nl30,
        "breadthScore": score,
        "regime": regime,
    }


def classify_quadrant(rs_ratio: float, rs_mom: float) -> str:
    if rs_ratio >= 100.0 and rs_mom >= 100.0:
        return "LEADING"
    if rs_ratio >= 100.0 and rs_mom < 100.0:
        return "WEAKENING"
    if rs_ratio < 100.0 and rs_mom >= 100.0:
        return "IMPROVING"
    return "LAGGING"


def compute_rrg_sectors(
    klines_1d: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
) -> list[dict[str, Any]]:
    btc_bars = klines_1d.get("BTC") or []
    btc_map = {day_key(b["ts"]): b["close"] for b in btc_bars if b["close"] > 0}
    btc_dates = sorted(btc_map.keys())[-90:]

    results: list[dict[str, Any]] = []
    for sec_id, members in SECTOR_MEMBERS.items():
        if sec_id == "BTC":
            tail_dates = btc_dates[-5:] if len(btc_dates) >= 5 else ["D-4", "D-3", "D-2", "D-1", "NOW"]
            btc_7d = (
                ((btc_map[btc_dates[-1]] - btc_map[btc_dates[-8]]) / btc_map[btc_dates[-8]]) * 100.0
                if len(btc_dates) >= 8 and btc_map[btc_dates[-8]] > 0
                else 0.0
            )
            btc_14d = (
                ((btc_map[btc_dates[-1]] - btc_map[btc_dates[-15]]) / btc_map[btc_dates[-15]]) * 100.0
                if len(btc_dates) >= 15 and btc_map[btc_dates[-15]] > 0
                else 0.0
            )
            results.append({
                "id": "BTC",
                "label": SECTOR_LABELS["BTC"],
                "rsRatio": 100.0,
                "rsMomentum": 100.0,
                "quadrant": "LEADING",
                "change7dPct": round(btc_7d, 2),
                "change14dPct": round(btc_14d, 2),
                "rsVsBtc7dPct": 0.0,
                "memberCount": 1,
                "topMembers": ["BTC"],
                "trail": [{"date": mmdd_key(d), "rsRatio": 100.0, "rsMomentum": 100.0} for d in tail_dates],
            })
            continue

        member_maps: dict[str, dict[str, float]] = {}
        for m in members:
            bars = klines_1d.get(m)
            if bars and len(bars) >= 35:
                member_maps[m] = {day_key(b["ts"]): b["close"] for b in bars if b["close"] > 0}
        if not member_maps or len(btc_dates) < 35:
            continue

        # Require dates where BTC and at least 50% (min 1) of available members have data
        min_needed = max(1, math.ceil(len(member_maps) * 0.5))
        common_dates = [
            d for d in btc_dates
            if sum(1 for mp in member_maps.values() if d in mp) >= min_needed
        ]
        if len(common_dates) < 35:
            continue

        # Base price per member = first common date where that member exists
        sec_idx: list[float] = []
        btc_idx: list[float] = []
        rs_raw: list[float] = []
        btc_base = btc_map[common_dates[0]]
        last_seen: dict[str, float] = {}
        first_seen: dict[str, float] = {}
        for d in common_dates:
            vals: list[float] = []
            for m, mp in member_maps.items():
                if d in mp:
                    if m not in first_seen:
                        first_seen[m] = mp[d]
                    last_seen[m] = mp[d]
                if m in last_seen and first_seen[m] > 0:
                    vals.append(last_seen[m] / first_seen[m])
            if not vals:
                continue
            s_val = sum(vals) / len(vals)
            b_val = btc_map[d] / btc_base
            sec_idx.append(s_val)
            btc_idx.append(b_val)
            rs_raw.append(s_val / b_val if b_val > 0 else 1.0)

        if len(rs_raw) < 35:
            continue

        rs_smooth = compute_ema_series(rs_raw, 10)
        rs_ratio_series: list[float] = []
        for i in range(len(rs_smooth)):
            win = rs_smooth[max(0, i - 29) : i + 1]
            m, sd = mean_std(win)
            z = (rs_smooth[i] - m) / sd if sd > 1e-12 else 0.0
            rs_ratio_series.append(clamp(100.0 + z * 5.0, 82.0, 118.0))

        roc5: list[float] = []
        for i in range(len(rs_ratio_series)):
            if i < 5 or rs_ratio_series[i - 5] <= 1e-9:
                roc5.append(0.0)
            else:
                roc5.append(((rs_ratio_series[i] - rs_ratio_series[i - 5]) / rs_ratio_series[i - 5]) * 100.0)

        rs_mom_series: list[float] = []
        for i in range(len(roc5)):
            win = roc5[max(0, i - 13) : i + 1]
            m, sd = mean_std(win)
            z = (roc5[i] - m) / sd if sd > 1e-12 else 0.0
            rs_mom_series.append(clamp(100.0 + z * 5.0, 82.0, 118.0))

        trail_len = min(5, len(common_dates))
        trail = [
            {
                "date": mmdd_key(common_dates[-trail_len + k]),
                "rsRatio": round(rs_ratio_series[-trail_len + k], 2),
                "rsMomentum": round(rs_mom_series[-trail_len + k], 2),
            }
            for k in range(trail_len)
        ]

        chg7 = ((sec_idx[-1] - sec_idx[-8]) / sec_idx[-8]) * 100.0 if len(sec_idx) >= 8 and sec_idx[-8] > 0 else 0.0
        chg14 = ((sec_idx[-1] - sec_idx[-15]) / sec_idx[-15]) * 100.0 if len(sec_idx) >= 15 and sec_idx[-15] > 0 else 0.0
        b7 = ((btc_idx[-1] - btc_idx[-8]) / btc_idx[-8]) * 100.0 if len(btc_idx) >= 8 and btc_idx[-8] > 0 else 0.0
        rs_vs_btc7 = (((1.0 + chg7 / 100.0) / max(0.01, 1.0 + b7 / 100.0)) - 1.0) * 100.0

        top_members = sorted(
            member_maps.keys(),
            key=lambda s: ticker_meta.get(s, {}).get("volume24hUsd", 0.0),
            reverse=True,
        )[:4]

        final_x = round(rs_ratio_series[-1], 2)
        final_y = round(rs_mom_series[-1], 2)
        results.append({
            "id": sec_id,
            "label": SECTOR_LABELS[sec_id],
            "rsRatio": final_x,
            "rsMomentum": final_y,
            "quadrant": classify_quadrant(final_x, final_y),
            "change7dPct": round(chg7, 2),
            "change14dPct": round(chg14, 2),
            "rsVsBtc7dPct": round(rs_vs_btc7, 2),
            "memberCount": len(member_maps),
            "topMembers": top_members,
            "trail": trail,
        })

    return results


def compute_rs_leaders(
    klines_1d: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
    top_n: int = 30,
) -> list[dict[str, Any]]:
    btc_bars = klines_1d.get("BTC") or []
    if len(btc_bars) < 35:
        return []
    btc_map = {day_key(b["ts"]): b["close"] for b in btc_bars if b["close"] > 0}
    btc_dates = sorted(btc_map.keys())
    btc_closes = [btc_map[d] for d in btc_dates]

    btc_7d_ret = (btc_closes[-1] - btc_closes[-8]) / btc_closes[-8] if len(btc_closes) >= 8 else 0.0
    btc_14d_ret = (btc_closes[-1] - btc_closes[-15]) / btc_closes[-15] if len(btc_closes) >= 15 else 0.0

    # Check if BTC dipped or experienced meaningful intra-week drawdown over last 7D
    btc_last7 = btc_closes[-8:]
    peak = btc_last7[0]
    btc_max_dd_7d = 0.0
    for px in btc_last7:
        if px > peak:
            peak = px
        dd = (peak - px) / peak if peak > 0 else 0.0
        if dd > btc_max_dd_7d:
            btc_max_dd_7d = dd
    btc_dipped = (btc_7d_ret <= 0.005) or (btc_max_dd_7d >= 0.03)

    candidates: list[dict[str, Any]] = []
    for sym, bars in klines_1d.items():
        if sym == "BTC" or len(bars) < 35:
            continue
        sym_map = {day_key(b["ts"]): b["close"] for b in bars if b["close"] > 0}
        common = [d for d in btc_dates if d in sym_map]
        if len(common) < 32:
            continue

        closes = [b["close"] for b in bars]
        px_now = ticker_meta.get(sym, {}).get("price") or closes[-1]
        if px_now <= 0:
            continue

        chg24 = ((closes[-1] - closes[-2]) / closes[-2]) * 100.0 if len(closes) >= 2 and closes[-2] > 0 else 0.0
        alt_7d_ret = (closes[-1] - closes[-8]) / closes[-8] if len(closes) >= 8 and closes[-8] > 0 else 0.0
        alt_14d_ret = (closes[-1] - closes[-15]) / closes[-15] if len(closes) >= 15 and closes[-15] > 0 else 0.0

        rs_7d_pct = (((1.0 + alt_7d_ret) / max(0.01, 1.0 + btc_7d_ret)) - 1.0) * 100.0
        rs_14d_pct = (((1.0 + alt_14d_ret) / max(0.01, 1.0 + btc_14d_ret)) - 1.0) * 100.0

        # Rolling 30D log-return beta & Pearson correlation vs BTC
        aligned_c = common[-31:]
        alt_rets: list[float] = []
        btc_rets: list[float] = []
        for i in range(1, len(aligned_c)):
            d0, d1 = aligned_c[i - 1], aligned_c[i]
            alt_rets.append(math.log(sym_map[d1] / sym_map[d0]))
            btc_rets.append(math.log(btc_map[d1] / btc_map[d0]))

        corr_30d = pearson_corr(alt_rets, btc_rets)
        n_r = len(btc_rets)
        mb = sum(btc_rets) / n_r if n_r > 0 else 0.0
        ma = sum(alt_rets) / n_r if n_r > 0 else 0.0
        cov = sum((alt_rets[i] - ma) * (btc_rets[i] - mb) for i in range(n_r))
        var_b = sum((btc_rets[i] - mb) ** 2 for i in range(n_r))
        beta_30d = clamp(cov / var_b, -2.0, 5.0) if var_b > 1e-12 else 1.0

        ema20 = compute_ema_series(closes, 20)[-1]
        atr14 = compute_atr14(bars, 14)
        dist_ema20_atr = clamp((px_now - ema20) / atr14, -10.0, 10.0) if atr14 > 1e-12 else 0.0
        above_50 = px_now >= compute_ema_series(closes, 50)[-1] if len(closes) >= 50 else px_now >= ema20
        above_200 = px_now >= compute_ema_series(closes, 200)[-1] if len(closes) >= 200 else above_50

        # Higher low check on ALT/BTC ratio
        has_higher_low = False
        if len(common) >= 15:
            ratios_14 = [sym_map[d] / btc_map[d] for d in common[-15:]]
            prev_low = min(ratios_14[:7])
            curr_low = min(ratios_14[7:])
            has_higher_low = (curr_low > prev_low * 0.998) and (ratios_14[-1] > curr_low)

        raw_strength = 0.6 * rs_7d_pct + 0.4 * rs_14d_pct
        candidates.append({
            "symbol": sym,
            "sector": SYMBOL_TO_SECTOR.get(sym, "L1"),
            "price": round_price(px_now),
            "change24hPct": round(chg24, 2),
            "change7dPct": round(alt_7d_ret * 100.0, 2),
            "change14dPct": round(alt_14d_ret * 100.0, 2),
            "volume24hUsd": round(ticker_meta.get(sym, {}).get("volume24hUsd", 0.0)),
            "rsVsBtc7dPct": round(rs_7d_pct, 2),
            "rsVsBtc14dPct": round(rs_14d_pct, 2),
            "_raw": raw_strength,
            "_higherLow": has_higher_low,
            "beta30d": round(beta_30d, 2),
            "corr30d": round(corr_30d, 2),
            "distEma20Atr": round(dist_ema20_atr, 2),
            "aboveEma50": above_50,
            "aboveEma200": above_200,
            "decoupled": bool(corr_30d < 0.35 and rs_7d_pct > 0),
        })

    if not candidates:
        return []

    raw_vals = sorted(c["_raw"] for c in candidates)
    n_c = len(raw_vals)
    top15_cutoff = raw_vals[max(0, int(math.floor(n_c * 0.85)) - 1)]

    for c in candidates:
        below = sum(1 for v in raw_vals if v < c["_raw"])
        pct_score = int(round(clamp((below / max(1, n_c - 1)) * 100.0, 0.0, 100.0)))
        c["rsCompositeScore"] = pct_score
        c["btcDipImmune"] = bool(
            btc_dipped and c["_higherLow"] and c["_raw"] >= top15_cutoff and c["rsVsBtc7dPct"] > 0
        )
        del c["_raw"]
        del c["_higherLow"]

    candidates.sort(key=lambda x: (x["btcDipImmune"], x["rsCompositeScore"], x["rsVsBtc7dPct"]), reverse=True)
    return candidates[:top_n]


def compute_pairs_zscore(
    klines_4h: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for sym_a, sym_b, sector in FIXED_PAIRS:
        bars_a = klines_4h.get(sym_a) or []
        bars_b = klines_4h.get(sym_b) or []
        map_a = {bucket_4h_key(b["ts"]): b["close"] for b in bars_a if b["close"] > 0}
        map_b = {bucket_4h_key(b["ts"]): b["close"] for b in bars_b if b["close"] > 0}
        common = sorted(set(map_a.keys()) & set(map_b.keys()))
        if len(common) < 45:
            continue

        # 60D correlation on 4H log returns (up to 360 bars)
        keys_60 = common[-360:]
        rets_a: list[float] = []
        rets_b: list[float] = []
        for i in range(1, len(keys_60)):
            k0, k1 = keys_60[i - 1], keys_60[i]
            rets_a.append(math.log(map_a[k1] / map_a[k0]))
            rets_b.append(math.log(map_b[k1] / map_b[k0]))
        corr_60d = pearson_corr(rets_a, rets_b)

        # 30D window (180 4H bars) for OLS hedged spread, Z-Score & AR(1) Half-Life
        keys_30 = common[-180:]
        log_a = [math.log(map_a[k]) for k in keys_30]
        log_b = [math.log(map_b[k]) for k in keys_30]
        ma, _ = mean_std(log_a)
        mb, _ = mean_std(log_b)
        var_b = sum((x - mb) ** 2 for x in log_b)
        cov_ab = sum((log_a[i] - ma) * (log_b[i] - mb) for i in range(len(log_a)))
        hedge_beta = clamp(cov_ab / var_b, 0.25, 4.0) if var_b > 1e-12 else 1.0

        spreads = [log_a[i] - hedge_beta * log_b[i] for i in range(len(log_a))]
        sp_mean, sp_std = mean_std(spreads)
        z_score = clamp((spreads[-1] - sp_mean) / sp_std, -6.0, 6.0) if sp_std > 1e-9 else 0.0

        # AR(1) Half-Life: Δs_t = λ * s_{t-1} + c
        s_lag = spreads[:-1]
        ds = [spreads[i] - spreads[i - 1] for i in range(1, len(spreads))]
        ms_lag, _ = mean_std(s_lag)
        mds, _ = mean_std(ds)
        var_lag = sum((x - ms_lag) ** 2 for x in s_lag)
        cov_lag = sum((s_lag[i] - ms_lag) * (ds[i] - mds) for i in range(len(s_lag)))
        lam = cov_lag / var_lag if var_lag > 1e-12 else 0.0
        half_life_days: float | None = None
        if lam < -1e-6:
            hl = (-math.log(2.0) / lam) / 6.0  # 6 x 4H bars per day
            if math.isfinite(hl) and 0.1 <= hl <= 180.0:
                half_life_days = round(hl, 1)

        px_a = ticker_meta.get(sym_a, {}).get("price") or map_a[keys_30[-1]]
        px_b = ticker_meta.get(sym_b, {}).get("price") or map_b[keys_30[-1]]
        ratio = px_a / px_b if px_b > 0 else 0.0
        extreme = bool(abs(z_score) >= 2.0 and corr_60d >= 0.72)
        direction = "SHORT_A_LONG_B" if z_score >= 1.5 else ("LONG_A_SHORT_B" if z_score <= -1.5 else "NEUTRAL")

        results.append({
            "id": f"{sym_a}_{sym_b}",
            "symbolA": sym_a,
            "symbolB": sym_b,
            "sector": sector,
            "priceA": round_price(px_a),
            "priceB": round_price(px_b),
            "ratio": round_price(ratio),
            "hedgeBeta": round(hedge_beta, 2),
            "zScore": round(z_score, 2),
            "corr60d": round(corr_60d, 2),
            "halfLifeDays": half_life_days,
            "extremeDivergence": extreme,
            "direction": direction,
            "spread30dMean": round(sp_mean, 4),
            "spread30dStd": round(sp_std, 4),
        })

    results.sort(key=lambda x: (x["extremeDivergence"], abs(x["zScore"])), reverse=True)
    return results


def fetch_kimchi_premium(
    ticker_meta: dict[str, dict[str, float]],
    klines_1d: dict[str, list[dict[str, float]]],
) -> dict[str, Any]:
    empty = {
        "usdKrwRate": None,
        "fxSource": "unavailable",
        "btcPremiumPct": None,
        "avgPremiumPct": None,
        "status": "UNAVAILABLE",
        "items": [],
    }
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fx_fut = pool.submit(fetch_json, "https://open.er-api.com/v6/latest/USD", 6, 0)
            mkt_fut = pool.submit(fetch_json, "https://api.upbit.com/v1/market/all?isDetails=false", 6, 0)
            fx_res = fx_fut.result()
            mkts = mkt_fut.result()

        usd_krw: float | None = None
        fx_source = "open.er-api.com"
        if isinstance(fx_res, dict) and isinstance(fx_res.get("rates"), dict):
            rate_raw = fx_res["rates"].get("KRW")
            if isinstance(rate_raw, (int, float)) and 900 <= float(rate_raw) <= 2200:
                usd_krw = float(rate_raw)

        if usd_krw is None:
            fk = fetch_json("https://api.frankfurter.app/latest?from=USD&to=KRW", timeout=6, retries=0)
            if isinstance(fk, dict) and isinstance(fk.get("rates"), dict):
                rate_raw = fk["rates"].get("KRW")
                if isinstance(rate_raw, (int, float)) and 900 <= float(rate_raw) <= 2200:
                    usd_krw = float(rate_raw)
                    fx_source = "frankfurter.app"

        if usd_krw is None or not isinstance(mkts, list):
            return empty

        valid_krw = {
            str(m.get("market") or "").upper()
            for m in mkts
            if isinstance(m, dict) and str(m.get("market") or "").startswith("KRW-")
        }
        selected_markets = [f"KRW-{s}" for s in UPBIT_TARGETS if f"KRW-{s}" in valid_krw]
        if not selected_markets:
            return empty

        upbit_url = f"https://api.upbit.com/v1/ticker?markets={','.join(selected_markets)}"
        tickers = fetch_json(upbit_url, timeout=7, retries=0)
        if not isinstance(tickers, list) or not tickers:
            return empty

        items: list[dict[str, Any]] = []
        for row in tickers:
            market = str(row.get("market") or "")
            if not market.startswith("KRW-"):
                continue
            sym = market[4:].upper()
            try:
                krw_px = float(row.get("trade_price") or 0.0)
                krw_vol = float(row.get("acc_trade_price_24h") or 0.0)
                chg_rate = float(row.get("signed_change_rate") or 0.0) * 100.0
            except (ValueError, TypeError):
                continue

            usd_px = ticker_meta.get(sym, {}).get("price") or 0.0
            if usd_px <= 0 and sym in klines_1d and klines_1d[sym]:
                usd_px = klines_1d[sym][-1]["close"]
            if krw_px <= 0 or usd_px <= 0:
                continue

            implied_usd = krw_px / usd_krw
            premium_pct = ((implied_usd - usd_px) / usd_px) * 100.0
            vol_usd = krw_vol / usd_krw
            hot = bool(premium_pct >= 3.0 and vol_usd >= 10_000_000)

            items.append({
                "symbol": sym,
                "krwPrice": round(krw_px, 2) if krw_px >= 10 else round(krw_px, 4),
                "usdPrice": round_price(usd_px),
                "impliedUsdPrice": round_price(implied_usd),
                "premiumPct": round(premium_pct, 2),
                "krwVolume24hUsd": round(vol_usd),
                "krwChange24hPct": round(chg_rate, 2),
                "koreanFlowHot": hot,
            })

        if not items:
            return empty

        btc_item = next((x for x in items if x["symbol"] == "BTC"), None)
        others = [x for x in items if x["symbol"] != "BTC"]
        others.sort(key=lambda x: (x["koreanFlowHot"], x["krwVolume24hUsd"]), reverse=True)
        final_items = ([btc_item] if btc_item else []) + others[:11]

        avg_prem = sum(x["premiumPct"] for x in final_items) / len(final_items)
        return {
            "usdKrwRate": round(usd_krw, 2),
            "fxSource": fx_source,
            "btcPremiumPct": btc_item["premiumPct"] if btc_item else None,
            "avgPremiumPct": round(avg_prem, 2),
            "status": "LIVE",
            "items": final_items,
        }
    except Exception:  # noqa: BLE001
        return empty


def derive_bot_hints(
    breadth: dict[str, Any],
    rrg: list[dict[str, Any]],
    pairs: list[dict[str, Any]],
) -> dict[str, Any]:
    regime = breadth["regime"]
    spot_allowed = regime != "BROAD_WEAKNESS"
    selectivity = (
        "BROAD"
        if regime == "HEALTHY_EXPANSION"
        else ("DEFENSIVE_HOLD" if regime == "BROAD_WEAKNESS" else "LEADERS_ONLY")
    )
    return {
        "spotAllowed": spot_allowed,
        "spotSelectivity": selectivity,
        "improvingSectors": [s["id"] for s in rrg if s["quadrant"] == "IMPROVING"],
        "leadingSectors": [s["id"] for s in rrg if s["quadrant"] == "LEADING" and s["id"] != "BTC"],
        "extremePairsCount": sum(1 for p in pairs if p["extremeDivergence"]),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect GOAT Market Breadth, RRG, RS Leaders, Pairs & Kimchi JSON.")
    parser.add_argument("--out-dir", required=True, help="Output directory for breadth-pairs.json")
    parser.add_argument("--top-coins", type=int, default=92, help="Top liquid CEX spot coins to include")
    args = parser.parse_args()

    t0 = time.time()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[breadth-pairs] Fetching Top {args.top_coins} CEX spot universe...")
    universe = fetch_top_universe(args.top_coins)
    symbols_1d = sorted(universe.keys())
    pair_symbols = sorted({s for a, b, _ in FIXED_PAIRS for s in (a, b)})

    print(f"[breadth-pairs] Fetching 1D(220) for {len(symbols_1d)} coins & 4H(360) for {len(pair_symbols)} pair coins...")
    klines_1d: dict[str, list[dict[str, float]]] = {}
    klines_4h: dict[str, list[dict[str, float]]] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futs_1d = {pool.submit(fetch_spot_klines, s, "1d", 220): s for s in symbols_1d}
        futs_4h = {pool.submit(fetch_spot_klines, s, "4h", 360): s for s in pair_symbols}
        for fut, sym in futs_1d.items():
            bars = fut.result()
            if bars:
                klines_1d[sym] = bars
        for fut, sym in futs_4h.items():
            bars = fut.result()
            if bars:
                klines_4h[sym] = bars

    if "BTC" not in klines_1d or len(klines_1d["BTC"]) < 35:
        raise RuntimeError("Failed to collect BTC 1D klines required for Breadth/RRG benchmark.")

    breadth = compute_breadth(klines_1d, universe)
    rrg_sectors = compute_rrg_sectors(klines_1d, universe)
    rs_leaders = compute_rs_leaders(klines_1d, universe, top_n=30)
    pairs = compute_pairs_zscore(klines_4h, universe)
    kimchi = fetch_kimchi_premium(universe, klines_1d)
    bot_hints = derive_bot_hints(breadth, rrg_sectors, pairs)

    quality = "FULL" if (breadth["universeSize"] >= 50 and len(pairs) >= 10) else "DEGRADED"
    payload = {
        "updatedAt": int(time.time() * 1000),
        "source": "kronos-feed",
        "telemetryQuality": quality,
        "breadth": breadth,
        "rrgSectors": rrg_sectors,
        "rsLeaders": rs_leaders,
        "pairs": pairs,
        "kimchi": kimchi,
        "botHints": bot_hints,
    }

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size_kb = len(encoded.encode("utf-8")) / 1024.0
    if size_kb >= 145.0:
        payload["rsLeaders"] = payload["rsLeaders"][:20]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        size_kb = len(encoded.encode("utf-8")) / 1024.0

    out_path = out_dir / "breadth-pairs.json"
    tmp_path = out_dir / "breadth-pairs.json.tmp"
    tmp_path.write_text(encoded, encoding="utf-8")
    os.replace(tmp_path, out_path)

    elapsed = time.time() - t0
    print(
        f"[breadth-pairs] Saved {out_path} ({size_kb:.1f} KB in {elapsed:.1f}s) | "
        f"Alts={breadth['universeSize']} Score={breadth['breadthScore']} Regime={breadth['regime']} "
        f">EMA50={breadth['pctAboveEma50']}% >EMA200={breadth['pctAboveEma200']}% | "
        f"RRG={len(rrg_sectors)} RS={len(rs_leaders)} Pairs={len(pairs)} "
        f"Kimchi={kimchi['status']}({kimchi['btcPremiumPct']}%)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
