#!/usr/bin/env python3
"""
GOAT Crypto Hub — TAB-03 V2 Market Breadth, Sector RRG, RS Leaders, Pairs Stat-Arb
& East-West Regional Flow Collector ($0/month).

Pure Python standard library implementation for fast, reliable GitHub Actions execution (< 30s).
Fetches:
  - Top 120 liquid CEX spot USDT coins (1D 220 bars, closed-bar sanitized)
  - Bulk Perp telemetry (Gate Futures + OKX Swap OI) for spotVolSharePct & Net Funding Carry
  - 4H (360 bars) klines for 18 Core pairs + top liquid intra-sector leaders (~36 coins)
  - Upbit KRW tickers (incl. KRW-USDT implied check) + Yahoo KRW=X FX (backup open.er-api / frankfurter)
  - Coinbase Public API USD tickers (BTC-USD, ETH-USD, SOL-USD)

Outputs compact breadth-pairs.json (schemaVersion=2, < 150 KB).
Note: botHints are intentionally omitted from the public feed JSON and computed server-side in CF Worker.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
HTTP_TIMEOUT_SEC = 8
DAY_MS = 86_400_000
H4_MS = 4 * 3_600_000

EXCLUDED_BASES = {
    "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDE", "USDP", "PYUSD", "USD1",
    "USDD", "FRAX", "LUSD", "GUSD", "RLUSD", "USD0", "USDS", "SUSDS", "SUSDE", "EURC",
    "EUR", "EURI", "AEUR", "GBP", "TRY", "BRL", "JPY", "USTC", "USDT0", "BSC-USD",
    "PAXG", "XAUT", "WBTC", "WBETH", "STETH", "WSTETH", "WEETH", "BNSOL", "CBETH",
    "CBBTC", "RETH", "WETH", "WBNB", "WSOL", "BETH", "EZETH", "JITOSOL", "MSOL",
    "XAU", "XAG", "GOLD", "SILVER", "OIL", "WTI", "BRENT", "BTCDOM", "USDG", "USDY",
    "BUIDL", "USYC", "FIGR_HELOC", "AETHUSDT", "SYRUPUSDC", "BFUSD", "RWUSD", "U",
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOG", "GOOGL", "MSTR", "COIN",
    "HOOD", "PLTR", "AMD", "NFLX", "INTC", "BABA", "SPY", "QQQ", "XUSD", "EURT",
    "USDF", "SUSD", "USDJ", "SOXLB", "MSTRB", "CRCLB", "COINB", "TSLAB", "NVDAB",
    "AAPLB", "SPYB", "QQQB", "AMZNB", "GOOGB", "METAB", "MSFTB", "PLTRB", "HOODB",
    "AMDB", "INTCB", "NFLXB", "BABAB", "GLDB", "SLVB", "XAUTB", "USDEB",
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
    "OTHER": "Other",
}

SECTOR_MEMBERS: dict[str, list[str]] = {
    "BTC": ["BTC"],
    "ETH": ["ETH"],
    "L1": ["SOL", "BNB", "SUI", "XRP", "ADA", "AVAX", "TRX", "TON", "APT", "SEI", "S"],
    "L2": ["ARB", "OP", "POL", "STRK", "IMX", "ZK", "STX", "MANTA", "METIS", "MNT"],
    "AI": ["TAO", "NEAR", "ICP", "RENDER", "FET", "WLD", "GRT", "ARKM", "VIRTUAL", "AKT"],
    "DEFI": ["HYPE", "AAVE", "UNI", "ENA", "LDO", "PENDLE", "CRV", "EIGEN", "JUP", "INJ", "JTO", "CAKE"],
    "MEME": ["DOGE", "SHIB", "PEPE", "FLOKI", "WIF", "BONK", "PENGU", "TRUMP", "POPCAT", "PNUT"],
    "RWA_INFRA": ["LINK", "ONDO", "PYTH", "FIL", "AR", "HBAR", "QNT", "VET", "TIA", "ATOM"],
}

# Build reverse lookup for coin -> primary sector (fallback = OTHER, never pollute L1)
SYMBOL_TO_SECTOR: dict[str, str] = {}
for _sec, _syms in SECTOR_MEMBERS.items():
    for _s in _syms:
        if _s not in SYMBOL_TO_SECTOR:
            SYMBOL_TO_SECTOR[_s] = _sec

FIXED_PAIRS: list[tuple[str, str, str]] = [
    ("SOL", "ETH", "L1"),
    ("SUI", "APT", "L1"),
    ("AVAX", "NEAR", "L1"),
    ("BNB", "SOL", "L1"),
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
    "USDT", "BTC", "ETH", "SOL", "XRP", "DOGE", "SUI", "ADA", "AVAX", "LINK", "NEAR",
    "PEPE", "SHIB", "ARB", "OP", "TAO", "AAVE", "UNI", "SEI", "APT", "RENDER",
]

COINBASE_TARGETS = ["BTC", "ETH", "SOL"]


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def round_price(px: float) -> float:
    if not math.isfinite(px) or px <= 0:
        return 0.0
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
                headers={
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "User-Agent": USER_AGENT,
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            if attempt < retries:
                time.sleep(0.25 * (attempt + 1))
    return None


def strip_incomplete_bar(
    bars: list[dict[str, float]],
    interval_ms: int,
    now_ms: int,
) -> list[dict[str, float]]:
    if len(bars) >= 2 and (bars[-1]["ts"] + interval_ms) > now_ms:
        return bars[:-1]
    return bars


def fetch_top_universe(target_count: int = 120) -> tuple[dict[str, dict[str, float]], str]:
    """
    Returns (map symbol -> {price, change24hPct, volume24hUsd}, ref_source).
    Uses Binance Vision primary -> OKX fallback.
    """
    universe: dict[str, dict[str, float]] = {}
    ref_source = "binance-vision"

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

    if len(universe) < 25:
        ref_source = "okx"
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
                if px > 0 and qvol >= 1_000_000:
                    rows_okx.append((base, px, chg, qvol))
            rows_okx.sort(key=lambda r: r[3], reverse=True)
            for base, px, chg, qvol in rows_okx[:target_count]:
                if base not in universe:
                    universe[base] = {"price": px, "change24hPct": chg, "volume24hUsd": qvol}

    # Ensure BTC, ETH, all sector members, and all core pair symbols are queued for klines
    required: set[str] = {"BTC", "ETH", "SOL"}
    for sec_id, syms in SECTOR_MEMBERS.items():
        if sec_id != "OTHER":
            required.update(syms)
    for a, b, _ in FIXED_PAIRS:
        required.add(a)
        required.add(b)
    for sym in required:
        if sym not in universe:
            universe[sym] = {"price": 0.0, "change24hPct": 0.0, "volume24hUsd": 0.0}

    return universe, ref_source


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
            base = contract[:-5].upper()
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
            base = inst[:-10].upper()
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


def trimmed_mean(values: list[float], trim_frac: float = 0.10) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    if n >= 5:
        k = max(1, int(math.floor(n * trim_frac)))
        if n - 2 * k >= 1:
            core = s[k : n - k]
            return sum(core) / len(core)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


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
    return int(ts_ms // H4_MS)


def solve_linear_3x3(mat: list[list[float]], rhs: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting for 3x3 OLS normal equations."""
    a = [row[:] + [rhs[i]] for i, row in enumerate(mat)]
    n = 3
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-14:
            return None
        if piv != col:
            a[col], a[piv] = a[piv], a[col]
        div = a[col][col]
        for j in range(col, n + 1):
            a[col][j] /= div
        for r in range(n):
            if r == col:
                continue
            fac = a[r][col]
            for j in range(col, n + 1):
                a[r][j] -= fac * a[col][j]
    return [a[i][n] for i in range(n)]


def invert_3x3(mat: list[list[float]]) -> list[list[float]] | None:
    cols = []
    for k in range(3):
        rhs = [1.0 if i == k else 0.0 for i in range(3)]
        sol = solve_linear_3x3(mat, rhs)
        if sol is None:
            return None
        cols.append(sol)
    return [[cols[j][i] for j in range(3)] for i in range(3)]


def compute_engle_granger_adf1(spreads: list[float]) -> tuple[float | None, str]:
    """
    ADF(1) on OLS/RMA spread residual:
      ΔS_t = α + γ * S_{t-1} + δ * ΔS_{t-1} + ε_t
    MacKinnon Engle-Granger 2-variable critical values:
      <= -3.34 : STRONG (p < 5%)
      <= -3.04 : MODERATE (p < 10%)
      >  -3.04 : NON_STATIONARY
    """
    n = len(spreads)
    if n < 30:
        return None, "NON_STATIONARY"
    y: list[float] = []
    x1: list[float] = []
    x2: list[float] = []
    for t in range(2, n):
        y.append(spreads[t] - spreads[t - 1])
        x1.append(spreads[t - 1])
        x2.append(spreads[t - 1] - spreads[t - 2])
    m = len(y)
    if m < 25:
        return None, "NON_STATIONARY"

    # X'X (3x3) for [1, x1, x2]
    xtx = [[0.0, 0.0, 0.0] for _ in range(3)]
    xty = [0.0, 0.0, 0.0]
    for i in range(m):
        row = (1.0, x1[i], x2[i])
        yi = y[i]
        for r in range(3):
            xty[r] += row[r] * yi
            for c in range(3):
                xtx[r][c] += row[r] * row[c]

    inv = invert_3x3(xtx)
    if inv is None:
        return None, "NON_STATIONARY"
    beta = [sum(inv[r][c] * xty[c] for c in range(3)) for r in range(3)]
    rss = 0.0
    for i in range(m):
        pred = beta[0] + beta[1] * x1[i] + beta[2] * x2[i]
        err = y[i] - pred
        rss += err * err
    dof = m - 3
    if dof <= 0:
        return None, "NON_STATIONARY"
    sigma2 = rss / dof
    se_gamma_sq = sigma2 * inv[1][1]
    if se_gamma_sq <= 1e-18:
        return None, "NON_STATIONARY"
    t_stat = beta[1] / math.sqrt(se_gamma_sq)
    if not math.isfinite(t_stat):
        return None, "NON_STATIONARY"
    t_stat = clamp(t_stat, -15.0, 15.0)
    level = "STRONG" if t_stat <= -3.34 else ("MODERATE" if t_stat <= -3.04 else "NON_STATIONARY")
    return round(t_stat, 2), level


def compute_variance_ratio(spreads: list[float], q: int = 4) -> float | None:
    if len(spreads) < q * 8:
        return None
    d1 = [spreads[i] - spreads[i - 1] for i in range(1, len(spreads))]
    dq = [spreads[i] - spreads[i - q] for i in range(q, len(spreads))]
    _, s1 = mean_std(d1)
    _, sq = mean_std(dq)
    v1 = s1 * s1
    vq = sq * sq
    if v1 <= 1e-14:
        return None
    vr = vq / (q * v1)
    if not math.isfinite(vr):
        return None
    return round(clamp(vr, 0.0, 5.0), 2)


def compute_rma_beta(log_a: list[float], log_b: list[float]) -> float:
    """
    Volatility-Normalized TLS / Reduced Major Axis hedge ratio:
      beta = std(logA) / std(logB) when cov(logA, logB) > 0
    Strictly symmetric: beta(A|B) = 1 / beta(B|A) inside [0.25, 4.0].
    """
    n = min(len(log_a), len(log_b))
    if n < 5:
        return 1.0
    la = log_a[-n:]
    lb = log_b[-n:]
    ma, sa = mean_std(la)
    mb, sb = mean_std(lb)
    if sb <= 1e-12 or sa <= 1e-12:
        return 1.0
    cov = sum((la[i] - ma) * (lb[i] - mb) for i in range(n)) / n
    if cov <= 0:
        return 1.0
    return clamp(sa / sb, 0.25, 4.0)


def compute_breadth(
    klines_1d_closed: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
) -> dict[str, Any]:
    btc_bars = klines_1d_closed.get("BTC") or []
    btc_closes = [b["close"] for b in btc_bars]
    btc_price = ticker_meta.get("BTC", {}).get("price") or (btc_closes[-1] if btc_closes else 0.0)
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
    btc_above_20 = btc_closes[-1] >= btc_ema20 if btc_closes else False
    btc_above_50 = btc_closes[-1] >= btc_ema50 if btc_closes else False
    btc_above_200 = btc_closes[-1] >= btc_ema200 if btc_closes else False

    has_vol_meta = any(m.get("volume24hUsd", 0.0) > 0 for m in ticker_meta.values())

    eligible_alts: list[tuple[str, list[dict[str, float]], dict[str, float], dict[str, float], dict[str, float], dict[str, float]]] = []
    # (sym, bars, close_by_date, ema20_by_date, ema50_by_date, ema200_by_date)
    vol_weights: dict[str, float] = {}

    e20_tot = e20_abv = 0
    e50_tot = e50_abv = 0
    e200_tot = e200_abv = 0
    w50_tot = w50_abv = 0.0
    adv24 = dec24 = 0
    adv7 = dec7 = 0
    nh30 = nl30 = 0
    alt_count = 0

    for sym, bars in klines_1d_closed.items():
        if sym == "BTC" or len(bars) < 60:
            continue
        vol = ticker_meta.get(sym, {}).get("volume24hUsd", 0.0)
        if has_vol_meta and vol < 1_500_000:
            continue
        closes = [b["close"] for b in bars]
        c_now = closes[-1]
        if c_now <= 0:
            continue
        alt_count += 1
        w = math.sqrt(clamp(vol if vol > 0 else 5_000_000.0, 1_000_000.0, 1_000_000_000.0))
        vol_weights[sym] = w

        e20_s = compute_ema_series(closes, 20)
        e50_s = compute_ema_series(closes, 50)
        e200_s = compute_ema_series(closes, 200) if len(closes) >= 200 else []

        dates = [day_key(b["ts"]) for b in bars]
        c_map = {dates[i]: closes[i] for i in range(len(bars))}
        e20_map = {dates[i]: e20_s[i] for i in range(19, len(bars))}
        e50_map = {dates[i]: e50_s[i] for i in range(49, len(bars))}
        e200_map = {dates[i]: e200_s[i] for i in range(199, len(bars))} if e200_s else {}
        eligible_alts.append((sym, bars, c_map, e20_map, e50_map, e200_map))

        e20_tot += 1
        if c_now > e20_s[-1]:
            e20_abv += 1

        e50_tot += 1
        w50_tot += w
        if c_now > e50_s[-1]:
            e50_abv += 1
            w50_abv += w

        if e200_s:
            e200_tot += 1
            if c_now > e200_s[-1]:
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
    liq_w50 = round((w50_abv / w50_tot) * 100.0, 1) if w50_tot > 0 else pct50
    adv7_pct = (adv7 / (adv7 + dec7) * 100.0) if (adv7 + dec7) > 0 else 50.0

    # Backfill 30D Breadth history directly from 220-bar daily klines in RAM (zero cold-start)
    btc_by_date = {day_key(b["ts"]): b["close"] for b in btc_bars if b["close"] > 0}
    hist_dates = sorted(btc_by_date.keys())[-30:]
    history_30d: list[dict[str, Any]] = []
    for d in hist_dates:
        h20_t = h20_a = h50_t = h50_a = h200_t = h200_a = 0
        hw50_t = hw50_a = 0.0
        for sym, _bars, c_map, e20_map, e50_map, e200_map in eligible_alts:
            cv = c_map.get(d)
            if cv is None:
                continue
            ev20 = e20_map.get(d)
            if ev20 is not None:
                h20_t += 1
                if cv > ev20:
                    h20_a += 1
            ev50 = e50_map.get(d)
            if ev50 is not None:
                w = vol_weights[sym]
                h50_t += 1
                hw50_t += w
                if cv > ev50:
                    h50_a += 1
                    hw50_a += w
            ev200 = e200_map.get(d)
            if ev200 is not None:
                h200_t += 1
                if cv > ev200:
                    h200_a += 1
        hp20 = round((h20_a / h20_t) * 100.0, 1) if h20_t > 0 else pct20
        hp50 = round((h50_a / h50_t) * 100.0, 1) if h50_t > 0 else hp20
        hp200 = round((h200_a / h200_t) * 100.0, 1) if h200_t > 0 else hp50
        hw50 = round((hw50_a / hw50_t) * 100.0, 1) if hw50_t > 0 else hp50
        history_30d.append({
            "date": d,
            "pctAboveEma20": hp20,
            "pctAboveEma50": hp50,
            "pctAboveEma200": hp200,
            "liqWeightedEma50": hw50,
            "btcClose": round_price(btc_by_date[d]),
        })

    # Detect BREADTH_THRUST: within any <=5-day span ending in last 5 days, % > EMA20 jumps <20 -> >65 (latest >=55)
    breadth_thrust = False
    if len(history_30d) >= 6:
        nh = len(history_30d)
        latest_e20 = history_30d[-1]["pctAboveEma20"]
        if latest_e20 >= 55.0:
            for end_idx in range(max(1, nh - 5), nh):
                if history_30d[end_idx]["pctAboveEma20"] > 65.0:
                    start_lo = max(0, end_idx - 5)
                    if any(history_30d[j]["pctAboveEma20"] < 20.0 for j in range(start_lo, end_idx)):
                        breadth_thrust = True
                        break

    # Detect BEARISH_DIVERGENCE: last 3D BTC max >= earlier 11D max * 0.995 while latest %>EMA50 <= earlier_max - 12 & <65
    bearish_divergence = False
    if len(history_30d) >= 14:
        win14 = history_30d[-14:]
        earlier = win14[:11]
        recent3 = win14[11:]
        btc_early_max = max(x["btcClose"] for x in earlier)
        btc_recent_max = max(x["btcClose"] for x in recent3)
        e50_early_max = max(x["pctAboveEma50"] for x in earlier)
        e50_latest = win14[-1]["pctAboveEma50"]
        if (
            btc_early_max > 0
            and btc_recent_max >= btc_early_max * 0.995
            and e50_latest <= (e50_early_max - 12.0)
            and e50_latest < 65.0
        ):
            bearish_divergence = True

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
        "ema20Eligible": e20_tot,
        "ema50Eligible": e50_tot,
        "ema200Eligible": e200_tot,
        "liqWeightedAboveEma50": liq_w50,
        "breadthThrust": breadth_thrust,
        "bearishDivergence": bearish_divergence,
        "history30d": history_30d,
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
    klines_1d_closed: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
) -> list[dict[str, Any]]:
    btc_bars = klines_1d_closed.get("BTC") or []
    btc_map = {day_key(b["ts"]): b["close"] for b in btc_bars if b["close"] > 0}
    btc_dates = sorted(btc_map.keys())[-90:]

    results: list[dict[str, Any]] = []
    for sec_id, members in SECTOR_MEMBERS.items():
        if sec_id == "OTHER":
            continue
        if sec_id == "BTC":
            tail_dates = btc_dates[-5:] if len(btc_dates) >= 5 else ["D-4", "D-3", "D-2", "D-1", "NOW"]
            btc_closes = [btc_map[d] for d in btc_dates]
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
            btc_ema20 = compute_ema_series(btc_closes, 20)[-1] if len(btc_closes) >= 20 else (btc_closes[-1] if btc_closes else 0.0)
            usd_above = bool(btc_closes and btc_closes[-1] >= btc_ema20)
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
                "usdAboveEma20": usd_above,
                "usdReturn7dPct": round(btc_7d, 2),
                "defensiveLeading": False,
                "vectorVelocity": 0.0,
                "isClockwise": False,
            })
            continue

        member_maps: dict[str, dict[str, float]] = {}
        for m in members:
            bars = klines_1d_closed.get(m)
            if bars and len(bars) >= 35:
                member_maps[m] = {day_key(b["ts"]): b["close"] for b in bars if b["close"] > 0}
        if not member_maps or len(btc_dates) < 35:
            continue

        min_needed = max(1, math.ceil(len(member_maps) * 0.5))
        common_dates = [
            d for d in btc_dates
            if sum(1 for mp in member_maps.values() if d in mp) >= min_needed
        ]
        if len(common_dates) < 35:
            continue

        # Daily Rebalanced Trimmed-Mean Return Index (prevents micro-cap drift-weight bias)
        sec_idx: list[float] = [1.0]
        btc_idx: list[float] = [1.0]
        rs_raw: list[float] = [1.0]
        for i in range(1, len(common_dates)):
            d_prev = common_dates[i - 1]
            d_curr = common_dates[i]
            rets: list[float] = []
            for mp in member_maps.values():
                p0 = mp.get(d_prev)
                p1 = mp.get(d_curr)
                if p0 is not None and p1 is not None and p0 > 0 and p1 > 0:
                    rets.append(clamp(math.log(p1 / p0), -0.5, 0.5))
            avg_log_ret = trimmed_mean(rets, 0.10) if rets else 0.0
            s_val = sec_idx[-1] * math.exp(avg_log_ret)
            b_ret = math.log(btc_map[d_curr] / btc_map[d_prev]) if btc_map[d_prev] > 0 else 0.0
            b_val = btc_idx[-1] * math.exp(b_ret)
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

        roc5_smooth = compute_ema_series(roc5, 5)
        rs_mom_series: list[float] = []
        for i in range(len(roc5_smooth)):
            win = roc5_smooth[max(0, i - 13) : i + 1]
            m, sd = mean_std(win)
            z = (roc5_smooth[i] - m) / sd if sd > 1e-12 else 0.0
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

        velocity = 0.0
        for k in range(1, len(trail)):
            dx = trail[k]["rsRatio"] - trail[k - 1]["rsRatio"]
            dy = trail[k]["rsMomentum"] - trail[k - 1]["rsMomentum"]
            velocity += math.hypot(dx, dy)

        is_clockwise = False
        if len(trail) >= 2:
            x0 = trail[0]["rsRatio"] - 100.0
            y0 = trail[0]["rsMomentum"] - 100.0
            x1 = trail[-1]["rsRatio"] - 100.0
            y1 = trail[-1]["rsMomentum"] - 100.0
            is_clockwise = (x0 * y1 - y0 * x1) < 0.0

        chg7 = ((sec_idx[-1] - sec_idx[-8]) / sec_idx[-8]) * 100.0 if len(sec_idx) >= 8 and sec_idx[-8] > 0 else 0.0
        chg14 = ((sec_idx[-1] - sec_idx[-15]) / sec_idx[-15]) * 100.0 if len(sec_idx) >= 15 and sec_idx[-15] > 0 else 0.0
        b7 = ((btc_idx[-1] - btc_idx[-8]) / btc_idx[-8]) * 100.0 if len(btc_idx) >= 8 and btc_idx[-8] > 0 else 0.0
        rs_vs_btc7 = (((1.0 + chg7 / 100.0) / max(0.01, 1.0 + b7 / 100.0)) - 1.0) * 100.0

        sec_ema20 = compute_ema_series(sec_idx, 20)[-1] if len(sec_idx) >= 20 else sec_idx[-1]
        usd_above_ema20 = bool(sec_idx[-1] >= sec_ema20)

        final_x = round(rs_ratio_series[-1], 2)
        final_y = round(rs_mom_series[-1], 2)
        quad = classify_quadrant(final_x, final_y)
        def_leading = bool(quad == "LEADING" and not usd_above_ema20)

        top_members = sorted(
            member_maps.keys(),
            key=lambda s: ticker_meta.get(s, {}).get("volume24hUsd", 0.0),
            reverse=True,
        )[:4]

        results.append({
            "id": sec_id,
            "label": SECTOR_LABELS[sec_id],
            "rsRatio": final_x,
            "rsMomentum": final_y,
            "quadrant": quad,
            "change7dPct": round(chg7, 2),
            "change14dPct": round(chg14, 2),
            "rsVsBtc7dPct": round(rs_vs_btc7, 2),
            "memberCount": len(member_maps),
            "topMembers": top_members,
            "trail": trail,
            "usdAboveEma20": usd_above_ema20,
            "usdReturn7dPct": round(chg7, 2),
            "defensiveLeading": def_leading,
            "vectorVelocity": round(velocity, 2),
            "isClockwise": is_clockwise,
        })

    return results


def compute_asymmetric_beta(
    alt_rets: list[float],
    btc_rets: list[float],
) -> tuple[float, float, float, float]:
    """Returns (beta_30d, downside_beta, upside_beta, corr_30d)."""
    n = min(len(alt_rets), len(btc_rets))
    if n < 3:
        return 1.0, 1.0, 1.0, 0.0
    a_r = alt_rets[-n:]
    b_r = btc_rets[-n:]
    corr = pearson_corr(a_r, b_r)
    mb = sum(b_r) / n
    ma = sum(a_r) / n
    cov = sum((a_r[i] - ma) * (b_r[i] - mb) for i in range(n))
    var_b = sum((b_r[i] - mb) ** 2 for i in range(n))
    beta = clamp(cov / var_b, -2.0, 5.0) if var_b > 1e-12 else 1.0

    # Downside / Upside beta (zero-origin regression on red/green BTC sessions)
    down_pairs = [(a_r[i], b_r[i]) for i in range(n) if b_r[i] < 0]
    up_pairs = [(a_r[i], b_r[i]) for i in range(n) if b_r[i] > 0]

    def side_beta(pairs: list[tuple[float, float]]) -> float:
        if len(pairs) < 3:
            return beta
        num = sum(a * b for a, b in pairs)
        den = sum(b * b for _, b in pairs)
        if den <= 1e-12:
            return beta
        return clamp(num / den, -2.0, 5.0)

    b_down = side_beta(down_pairs)
    b_up = side_beta(up_pairs)
    return beta, b_down, b_up, corr


def compute_rs_leaders_and_universe(
    klines_1d_closed: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
    perp_map: dict[str, dict[str, float]],
    top_n: int = 30,
    compact_limit: int = 100,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, float]]:
    btc_bars = klines_1d_closed.get("BTC") or []
    if len(btc_bars) < 35:
        return [], [], {}
    btc_map = {day_key(b["ts"]): b["close"] for b in btc_bars if b["close"] > 0}
    btc_dates = sorted(btc_map.keys())
    btc_closes = [btc_map[d] for d in btc_dates]

    btc_7d_ret = (btc_closes[-1] - btc_closes[-8]) / btc_closes[-8] if len(btc_closes) >= 8 else 0.0
    btc_14d_ret = (btc_closes[-1] - btc_closes[-15]) / btc_closes[-15] if len(btc_closes) >= 15 else 0.0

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
    btc_beta_map: dict[str, float] = {"BTC": 1.0}

    for sym, bars in klines_1d_closed.items():
        if sym == "BTC" or len(bars) < 35:
            continue
        sym_map = {day_key(b["ts"]): b["close"] for b in bars if b["close"] > 0}
        common = [d for d in btc_dates if d in sym_map]
        if len(common) < 32:
            continue

        closes = [b["close"] for b in bars]
        c_last_closed = closes[-1]
        px_now = ticker_meta.get(sym, {}).get("price") or c_last_closed
        if px_now <= 0:
            continue

        spot_vol = ticker_meta.get(sym, {}).get("volume24hUsd", 0.0)
        perp_info = perp_map.get(sym)
        spot_vol_share: float | None = None
        if perp_info and perp_info["perpVol24hUsd"] > 0 and spot_vol > 0:
            spot_vol_share = round((spot_vol / (spot_vol + perp_info["perpVol24hUsd"])) * 100.0, 1)

        chg24 = ((closes[-1] - closes[-2]) / closes[-2]) * 100.0 if len(closes) >= 2 and closes[-2] > 0 else 0.0
        alt_7d_ret = (closes[-1] - closes[-8]) / closes[-8] if len(closes) >= 8 and closes[-8] > 0 else 0.0
        alt_14d_ret = (closes[-1] - closes[-15]) / closes[-15] if len(closes) >= 15 and closes[-15] > 0 else 0.0

        rs_7d_pct = (((1.0 + alt_7d_ret) / max(0.01, 1.0 + btc_7d_ret)) - 1.0) * 100.0
        rs_14d_pct = (((1.0 + alt_14d_ret) / max(0.01, 1.0 + btc_14d_ret)) - 1.0) * 100.0

        # Rolling 30D log-return Beta (all/down/up) & Pearson Corr vs BTC
        aligned_c = common[-31:]
        alt_rets: list[float] = []
        btc_rets: list[float] = []
        for i in range(1, len(aligned_c)):
            d0, d1 = aligned_c[i - 1], aligned_c[i]
            alt_rets.append(math.log(sym_map[d1] / sym_map[d0]))
            btc_rets.append(math.log(btc_map[d1] / btc_map[d0]))

        beta_30d, beta_down, beta_up, corr_30d = compute_asymmetric_beta(alt_rets, btc_rets)
        btc_beta_map[sym] = round(beta_30d, 3)
        convexity = round(clamp(beta_up / max(0.25, beta_down), 0.0, 6.0), 2)

        # Sharpe-RS (14D relative return / 14D relative daily return volatility)
        rel_rets_14: list[float] = []
        if len(alt_rets) >= 14:
            for i in range(-14, 0):
                rel_rets_14.append((alt_rets[i] - btc_rets[i]) * 100.0)
        _, rel_std = mean_std(rel_rets_14)
        rel_vol_14 = rel_std * math.sqrt(14.0) if rel_std > 0 else 0.0
        sharpe_rs = round(clamp(rs_14d_pct / max(2.0, rel_vol_14), -5.0, 5.0), 2)

        ema20_series = compute_ema_series(closes, 20)
        ema20_closed = ema20_series[-1]
        atr14 = compute_atr14(bars, 14)
        atr14d_pct = round((atr14 / c_last_closed) * 100.0, 2) if c_last_closed > 0 and atr14 > 0 else 0.0
        dist_ema20_atr = clamp((px_now - ema20_closed) / atr14, -10.0, 10.0) if atr14 > 1e-12 else 0.0

        above_20_closed = bool(c_last_closed >= ema20_closed)
        below_ema20_days = 0
        for idx in range(len(closes) - 1, 18, -1):
            if closes[idx] < ema20_series[idx]:
                below_ema20_days += 1
            else:
                break

        above_50 = bool(
            c_last_closed >= compute_ema_series(closes, 50)[-1]
            if len(closes) >= 50
            else above_20_closed
        )
        above_200 = bool(
            c_last_closed >= compute_ema_series(closes, 200)[-1]
            if len(closes) >= 200
            else above_50
        )

        # Higher low check on ALT/BTC ratio
        has_higher_low = False
        if len(common) >= 15:
            ratios_14 = [sym_map[d] / btc_map[d] for d in common[-15:]]
            prev_low = min(ratios_14[:7])
            curr_low = min(ratios_14[7:])
            has_higher_low = (curr_low > prev_low * 0.998) and (ratios_14[-1] > curr_low)

        spot_entry_ready = bool(
            above_50
            and -0.5 <= dist_ema20_atr <= 1.8
            and (spot_vol_share is None or spot_vol_share >= 30.0)
        )

        raw_strength = 0.6 * rs_7d_pct + 0.4 * rs_14d_pct
        candidates.append({
            "symbol": sym,
            "sector": SYMBOL_TO_SECTOR.get(sym, "OTHER"),
            "price": round_price(px_now),
            "change24hPct": round(chg24, 2),
            "change7dPct": round(alt_7d_ret * 100.0, 2),
            "change14dPct": round(alt_14d_ret * 100.0, 2),
            "volume24hUsd": round(spot_vol),
            "rsVsBtc7dPct": round(rs_7d_pct, 2),
            "rsVsBtc14dPct": round(rs_14d_pct, 2),
            "_raw": raw_strength,
            "_higherLow": has_higher_low,
            "_alt14dRet": alt_14d_ret,
            "beta30d": round(beta_30d, 2),
            "downsideBeta": round(beta_down, 2),
            "upsideBeta": round(beta_up, 2),
            "convexity": convexity,
            "corr30d": round(corr_30d, 2),
            "sharpeRs14d": sharpe_rs,
            "distEma20Atr": round(dist_ema20_atr, 2),
            "atr14dPct": atr14d_pct,
            "aboveEma20": above_20_closed,
            "belowEma20Days": below_ema20_days,
            "aboveEma50": above_50,
            "aboveEma200": above_200,
            "spotVolSharePct": spot_vol_share,
            "spotEntryReady": spot_entry_ready,
            "decoupled": bool(corr_30d < 0.35 and rs_7d_pct > 0 and (spot_vol == 0 or spot_vol >= 15_000_000)),
        })

    if not candidates:
        return [], [], btc_beta_map

    raw_vals = sorted(c["_raw"] for c in candidates)
    n_c = len(raw_vals)

    compact_all: list[dict[str, Any]] = []
    full_leaders: list[dict[str, Any]] = []

    for c in candidates:
        below = sum(1 for v in raw_vals if v < c["_raw"])
        pct_score = int(round(clamp((below / max(1, n_c - 1)) * 100.0, 0.0, 100.0)))
        dip_immune = bool(
            btc_dipped
            and c["downsideBeta"] < 0.70
            and c["rsVsBtc14dPct"] > 0
            and c["_alt14dRet"] > 0
            and c["_higherLow"]
        )
        compact_all.append({
            "symbol": c["symbol"],
            "sector": c["sector"],
            "price": c["price"],
            "volume24hUsd": c["volume24hUsd"],
            "atr14dPct": c["atr14dPct"],
            "distEma20Atr": c["distEma20Atr"],
            "rsRankPct": pct_score,
            "rs7dPct": c["rsVsBtc7dPct"],
            "rs14dPct": c["rsVsBtc14dPct"],
            "spotVolSharePct": c["spotVolSharePct"],
            "aboveEma20": c["aboveEma20"],
            "belowEma20Days": c["belowEma20Days"],
            "aboveEma50": c["aboveEma50"],
            "betaDown": c["downsideBeta"],
            "betaUp": c["upsideBeta"],
        })
        item = {k: v for k, v in c.items() if not k.startswith("_") and k != "aboveEma20"}
        item["rsCompositeScore"] = pct_score
        item["btcDipImmune"] = dip_immune
        full_leaders.append(item)

    full_leaders.sort(
        key=lambda x: (x["btcDipImmune"], x["spotEntryReady"], x["rsCompositeScore"], x["sharpeRs14d"]),
        reverse=True,
    )
    compact_all.sort(key=lambda x: x["volume24hUsd"], reverse=True)
    return full_leaders[:top_n], compact_all[:compact_limit], btc_beta_map


def evaluate_single_pair(
    sym_a: str,
    sym_b: str,
    sector: str,
    is_core: bool,
    bars_a_closed: list[dict[str, float]],
    bars_b_closed: list[dict[str, float]],
    ticker_meta: dict[str, dict[str, float]],
    perp_map: dict[str, dict[str, float]],
    btc_beta_map: dict[str, float],
) -> dict[str, Any] | None:
    map_a = {bucket_4h_key(b["ts"]): b["close"] for b in bars_a_closed if b["close"] > 0}
    map_b = {bucket_4h_key(b["ts"]): b["close"] for b in bars_b_closed if b["close"] > 0}
    common = sorted(set(map_a.keys()) & set(map_b.keys()))
    if len(common) < 60:
        return None

    # 60D correlation on 4H log returns (up to 360 closed bars)
    keys_60 = common[-360:]
    rets_a: list[float] = []
    rets_b: list[float] = []
    for i in range(1, len(keys_60)):
        k0, k1 = keys_60[i - 1], keys_60[i]
        rets_a.append(math.log(map_a[k1] / map_a[k0]))
        rets_b.append(math.log(map_b[k1] / map_b[k0]))
    corr_60d = pearson_corr(rets_a, rets_b)

    # 45D window (270 closed 4H bars) for Volatility-Normalized RMA TLS spread
    keys_45 = common[-270:]
    log_a = [math.log(map_a[k]) for k in keys_45]
    log_b = [math.log(map_b[k]) for k in keys_45]
    hedge_beta = compute_rma_beta(log_a, log_b)

    # Beta Drift: recent 15D (90 bars) vs prior 30D (180 bars)
    beta_drift_pct: float | None = None
    if len(log_a) >= 180:
        b_recent = compute_rma_beta(log_a[-90:], log_b[-90:])
        b_prior = compute_rma_beta(log_a[:-90], log_b[:-90])
        beta_drift_pct = round(clamp(abs(b_recent - b_prior) / max(0.05, b_prior) * 100.0, 0.0, 300.0), 1)

    spreads = [log_a[i] - hedge_beta * log_b[i] for i in range(len(log_a))]
    sp_mean, sp_std = mean_std(spreads)
    z_closed = clamp((spreads[-1] - sp_mean) / sp_std, -6.0, 6.0) if sp_std > 1e-9 else 0.0
    z_prev = clamp((spreads[-2] - sp_mean) / sp_std, -6.0, 6.0) if (len(spreads) >= 2 and sp_std > 1e-9) else z_closed

    px_a = ticker_meta.get(sym_a, {}).get("price") or map_a[keys_45[-1]]
    px_b = ticker_meta.get(sym_b, {}).get("price") or map_b[keys_45[-1]]
    if px_a > 0 and px_b > 0 and sp_std > 1e-9:
        live_spread = math.log(px_a) - hedge_beta * math.log(px_b)
        z_score = clamp((live_spread - sp_mean) / sp_std, -6.0, 6.0)
    else:
        z_score = z_closed

    z_turning_back = bool(
        (z_prev >= 1.0 and z_score < z_prev - 0.05)
        or (z_prev <= -1.0 and z_score > z_prev + 0.05)
    )

    z_spark = [
        round(clamp((s - sp_mean) / sp_std, -4.5, 4.5), 2) if sp_std > 1e-9 else 0.0
        for s in spreads[-24:]
    ]

    # Engle-Granger ADF(1) + Variance Ratio VR(4) on closed spread
    adf_stat, adf_level = compute_engle_granger_adf1(spreads)
    vr4 = compute_variance_ratio(spreads, q=4)

    # AR(1) Half-Life: Δs_t = λ * s_{t-1} + c (6 x 4H bars per day)
    s_lag = spreads[:-1]
    ds = [spreads[i] - spreads[i - 1] for i in range(1, len(spreads))]
    ms_lag, _ = mean_std(s_lag)
    mds, _ = mean_std(ds)
    var_lag = sum((x - ms_lag) ** 2 for x in s_lag)
    cov_lag = sum((s_lag[i] - ms_lag) * (ds[i] - mds) for i in range(len(s_lag)))
    lam = cov_lag / var_lag if var_lag > 1e-12 else 0.0
    half_life_days: float | None = None
    if lam < -1e-6:
        hl = (-math.log(2.0) / lam) / 6.0
        if math.isfinite(hl) and 0.1 <= hl <= 180.0:
            half_life_days = round(hl, 1)

    direction = "SHORT_A_LONG_B" if z_score >= 1.5 else ("LONG_A_SHORT_B" if z_score <= -1.5 else "NEUTRAL")

    # BTC-Beta Neutrality metrics for TAB-10 sizing
    beta_a = btc_beta_map.get(sym_a, 1.0)
    beta_b = btc_beta_map.get(sym_b, 1.0)
    pos_ba = max(0.05, beta_a)
    pos_bb = max(0.05, beta_b)
    beta_neutral_w_a = round(pos_bb / (pos_ba + pos_bb), 3)
    net_btc_at_hedge = round((beta_a - hedge_beta * beta_b) / (1.0 + hedge_beta), 3)

    # Perp tradability & Net Funding Carry
    perp_a = perp_map.get(sym_a)
    perp_b = perp_map.get(sym_b)
    has_perp_map = bool(perp_map)
    perp_both: bool | None = None
    min_oi: float | None = None
    fund_a: float | None = None
    fund_b: float | None = None
    net_fund_daily: float | None = None
    net_fund_apr: float | None = None
    if has_perp_map:
        perp_both = bool(perp_a and perp_b and perp_a["oiUsd"] > 0 and perp_b["oiUsd"] > 0)
        if perp_both and perp_a and perp_b:
            min_oi = round(min(perp_a["oiUsd"], perp_b["oiUsd"]))
            fund_a = round(perp_a["funding8hPct"], 4)
            fund_b = round(perp_b["funding8hPct"], 4)
            # Compute carry for actual direction (or fading current stretch when neutral)
            if z_score >= 0:
                daily = (perp_a["funding8hPct"] - perp_b["funding8hPct"]) * 3.0
            else:
                daily = (perp_b["funding8hPct"] - perp_a["funding8hPct"]) * 3.0
            net_fund_daily = round(daily, 4)
            net_fund_apr = round(daily * 365.0, 1)

    is_broken = bool(
        abs(z_score) > 3.8
        or (adf_stat is not None and adf_stat > -2.0 and (vr4 is None or vr4 >= 1.0))
        or (beta_drift_pct is not None and beta_drift_pct >= 45.0)
    )
    coint_ok = bool(
        (adf_stat is not None and adf_stat <= -3.04)
        or (adf_stat is not None and adf_stat <= -2.75 and vr4 is not None and vr4 < 0.85)
    )
    is_stat_arb = bool(
        not is_broken
        and 2.0 <= abs(z_score) <= 3.8
        and corr_60d >= 0.72
        and coint_ok
        and (half_life_days is not None and 0.5 <= half_life_days <= 10.0)
        and (beta_drift_pct is not None and beta_drift_pct < 25.0)
        and (net_fund_daily is None or net_fund_daily >= -0.05)
        and (perp_both is not False)
    )
    classification = "BROKEN_SPREAD" if is_broken else ("STAT_ARB_VALID" if is_stat_arb else "RELATIVE_MOMENTUM")
    ratio = px_a / px_b if px_b > 0 else 0.0

    return {
        "id": f"{sym_a}_{sym_b}",
        "symbolA": sym_a,
        "symbolB": sym_b,
        "sector": sector,
        "isCore": is_core,
        "priceA": round_price(px_a),
        "priceB": round_price(px_b),
        "ratio": round_price(ratio),
        "hedgeBeta": round(hedge_beta, 2),
        "zScore": round(z_score, 2),
        "zScorePrev4h": round(z_prev, 2),
        "zTurningBack": z_turning_back,
        "corr60d": round(corr_60d, 2),
        "halfLifeDays": half_life_days,
        "extremeDivergence": is_stat_arb,
        "classification": classification,
        "adfStat": adf_stat,
        "adfLevel": adf_level,
        "varianceRatio": vr4,
        "betaDriftPct": beta_drift_pct,
        "btcBetaA": round(beta_a, 2),
        "btcBetaB": round(beta_b, 2),
        "betaNeutralWeightA": beta_neutral_w_a,
        "netBtcExposureAtHedge": net_btc_at_hedge,
        "perpTradableBoth": perp_both,
        "minPerpOiUsd": min_oi,
        "fundingA8hPct": fund_a,
        "fundingB8hPct": fund_b,
        "netFundingDailyPct": net_fund_daily,
        "netFundingApr": net_fund_apr,
        "direction": direction,
        "spread30dMean": round(sp_mean, 4),
        "spread30dStd": round(sp_std, 4),
        "zSparkline": z_spark,
    }


def select_dynamic_pair_symbols(
    ticker_meta: dict[str, dict[str, float]],
    perp_map: dict[str, dict[str, float]],
    core_symbols: set[str],
    max_extra: int = 10,
) -> list[str]:
    """Pick extra top-liquid perp-tradable sector members for Dynamic Pairs discovery."""
    extras: list[tuple[float, str]] = []
    for sec_id, members in SECTOR_MEMBERS.items():
        if sec_id in ("BTC", "ETH", "OTHER"):
            continue
        for sym in members:
            if sym in core_symbols:
                continue
            vol = ticker_meta.get(sym, {}).get("volume24hUsd", 0.0)
            oi = perp_map.get(sym, {}).get("oiUsd", 0.0)
            if vol >= 15_000_000 and oi > 0:
                extras.append((vol, sym))
    extras.sort(reverse=True)
    return [s for _, s in extras[:max_extra]]


def compute_pairs_stat_arb(
    klines_4h_closed: dict[str, list[dict[str, float]]],
    ticker_meta: dict[str, dict[str, float]],
    perp_map: dict[str, dict[str, float]],
    btc_beta_map: dict[str, float],
    max_dynamic: int = 12,
) -> list[dict[str, Any]]:
    core_results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for sym_a, sym_b, sector in FIXED_PAIRS:
        bars_a = klines_4h_closed.get(sym_a) or []
        bars_b = klines_4h_closed.get(sym_b) or []
        item = evaluate_single_pair(
            sym_a, sym_b, sector, True, bars_a, bars_b, ticker_meta, perp_map, btc_beta_map
        )
        if item:
            core_results.append(item)
            seen_ids.add(f"{sym_a}_{sym_b}")
            seen_ids.add(f"{sym_b}_{sym_a}")

    # Dynamic intra-sector pairs ranked by structural quality (stable across intraday runs)
    dyn_candidates: list[tuple[tuple[int, float, float], dict[str, Any]]] = []
    for sec_id, members in SECTOR_MEMBERS.items():
        if sec_id in ("BTC", "ETH", "OTHER"):
            continue
        avail = [m for m in members if len(klines_4h_closed.get(m) or []) >= 90]
        avail.sort()  # deterministic order
        for i in range(len(avail)):
            for j in range(i + 1, len(avail)):
                a, b = avail[i], avail[j]
                if f"{a}_{b}" in seen_ids or f"{b}_{a}" in seen_ids:
                    continue
                if perp_map:
                    if not (perp_map.get(a, {}).get("oiUsd", 0.0) >= 2_000_000 and perp_map.get(b, {}).get("oiUsd", 0.0) >= 2_000_000):
                        continue
                item = evaluate_single_pair(
                    a, b, sec_id, False, klines_4h_closed[a], klines_4h_closed[b], ticker_meta, perp_map, btc_beta_map
                )
                if not item or item["corr60d"] < 0.72:
                    continue
                coint_tier = 2 if (item["adfStat"] is not None and item["adfStat"] <= -3.34) else (
                    1 if (item["adfStat"] is not None and item["adfStat"] <= -3.04) else 0
                )
                if coint_tier == 0 and item["corr60d"] < 0.80:
                    continue
                min_oi = float(item["minPerpOiUsd"] or 0.0)
                score_key = (coint_tier, item["corr60d"], min_oi)
                dyn_candidates.append((score_key, item))

    dyn_candidates.sort(key=lambda x: x[0], reverse=True)
    dyn_results = [it for _, it in dyn_candidates[:max_dynamic]]

    combined = core_results + dyn_results
    class_rank = {"STAT_ARB_VALID": 3, "RELATIVE_MOMENTUM": 2, "BROKEN_SPREAD": 1}
    combined.sort(
        key=lambda x: (class_rank.get(x["classification"], 0), x["isCore"], abs(x["zScore"])),
        reverse=True,
    )
    return combined


def fetch_yahoo_krw_fx() -> tuple[float | None, str]:
    hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
    sym = urllib.parse.quote("KRW=X", safe="")
    for host in hosts:
        url = f"https://{host}/v8/finance/chart/{sym}?range=5d&interval=1h"
        data = fetch_json(url, timeout=6, retries=0)
        try:
            res = data["chart"]["result"][0]
            reg_px = res.get("meta", {}).get("regularMarketPrice")
            if isinstance(reg_px, (int, float)) and 900 <= float(reg_px) <= 2200:
                return float(reg_px), f"yahoo:{host.split('.')[0]}"
            closes = [float(c) for c in res["indicators"]["quote"][0]["close"] if c is not None]
            if closes and 900 <= closes[-1] <= 2200:
                return closes[-1], f"yahoo:{host.split('.')[0]}"
        except Exception:  # noqa: BLE001
            pass
    return None, "unavailable"


def fetch_kimchi_premium(
    ticker_meta: dict[str, dict[str, float]],
    klines_1d_closed: dict[str, list[dict[str, float]]],
) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    is_weekend = bool(now_utc.weekday() >= 5)
    empty = {
        "usdKrwRate": None,
        "fxSource": "unavailable",
        "fxIsWeekend": is_weekend,
        "krwUsdtPrice": None,
        "btcPremiumPct": None,
        "avgPremiumPct": None,
        "status": "UNAVAILABLE",
        "items": [],
    }
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fx_fut = pool.submit(fetch_yahoo_krw_fx)
            mkt_fut = pool.submit(fetch_json, "https://api.upbit.com/v1/market/all?isDetails=false", 6, 0)
            usd_krw, fx_source = fx_fut.result()
            mkts = mkt_fut.result()

        if usd_krw is None:
            fx_res = fetch_json("https://open.er-api.com/v6/latest/USD", timeout=6, retries=0)
            if isinstance(fx_res, dict) and isinstance(fx_res.get("rates"), dict):
                rate_raw = fx_res["rates"].get("KRW")
                if isinstance(rate_raw, (int, float)) and 900 <= float(rate_raw) <= 2200:
                    usd_krw = float(rate_raw)
                    fx_source = "open.er-api.com"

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

        krw_usdt_px: float | None = None
        for row in tickers:
            if str(row.get("market") or "").upper() == "KRW-USDT":
                try:
                    px = float(row.get("trade_price") or 0.0)
                    if 900 <= px <= 2200:
                        krw_usdt_px = px
                except (ValueError, TypeError):
                    pass
                break

        raw_items: list[dict[str, Any]] = []
        for row in tickers:
            market = str(row.get("market") or "")
            if not market.startswith("KRW-"):
                continue
            sym = market[4:].upper()
            if sym == "USDT":
                continue
            try:
                krw_px = float(row.get("trade_price") or 0.0)
                krw_vol = float(row.get("acc_trade_price_24h") or 0.0)
                chg_rate = float(row.get("signed_change_rate") or 0.0) * 100.0
            except (ValueError, TypeError):
                continue

            usd_px = ticker_meta.get(sym, {}).get("price") or 0.0
            if usd_px <= 0 and sym in klines_1d_closed and klines_1d_closed[sym]:
                usd_px = klines_1d_closed[sym][-1]["close"]
            if krw_px <= 0 or usd_px <= 0:
                continue

            implied_usd = krw_px / usd_krw
            premium_pct = ((implied_usd - usd_px) / usd_px) * 100.0
            vol_usd = krw_vol / usd_krw
            local_prem_usdt: float | None = None
            if krw_usdt_px and krw_usdt_px > 0:
                local_prem_usdt = round((((krw_px / krw_usdt_px) - usd_px) / usd_px) * 100.0, 2)

            raw_items.append({
                "symbol": sym,
                "krwPrice": round(krw_px, 2) if krw_px >= 10 else round(krw_px, 4),
                "usdPrice": round_price(usd_px),
                "impliedUsdPrice": round_price(implied_usd),
                "premiumPct": round(premium_pct, 2),
                "krwVolume24hUsd": round(vol_usd),
                "krwChange24hPct": round(chg_rate, 2),
                "localPremiumVsUsdtPct": local_prem_usdt,
            })

        if not raw_items:
            return empty

        btc_item = next((x for x in raw_items if x["symbol"] == "BTC"), None)
        btc_prem = btc_item["premiumPct"] if btc_item else 0.0

        for it in raw_items:
            rel_prem = round(it["premiumPct"] - btc_prem, 2)
            local_p = it["localPremiumVsUsdtPct"]
            wallet_lock = bool(
                it["symbol"] != "BTC"
                and ((local_p is not None and local_p >= 4.0) or rel_prem >= 4.0)
            )
            hot = bool(it["premiumPct"] >= 3.0 and it["krwVolume24hUsd"] >= 10_000_000 and not wallet_lock)
            it["relativePremiumPct"] = rel_prem
            it["walletLockSuspect"] = wallet_lock
            it["koreanFlowHot"] = hot

        others = [x for x in raw_items if x["symbol"] != "BTC"]
        others.sort(key=lambda x: (x["walletLockSuspect"], x["koreanFlowHot"], x["krwVolume24hUsd"]), reverse=True)
        final_items = ([btc_item] if btc_item else []) + others[:11]

        avg_prem = sum(x["premiumPct"] for x in final_items) / len(final_items)
        return {
            "usdKrwRate": round(usd_krw, 2),
            "fxSource": fx_source,
            "fxIsWeekend": is_weekend,
            "krwUsdtPrice": round(krw_usdt_px, 2) if krw_usdt_px is not None else None,
            "btcPremiumPct": btc_item["premiumPct"] if btc_item else None,
            "avgPremiumPct": round(avg_prem, 2),
            "status": "LIVE",
            "items": final_items,
        }
    except Exception:  # noqa: BLE001
        return empty


def fetch_coinbase_premium(
    ticker_meta: dict[str, dict[str, float]],
    ref_source: str,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = {
            sym: pool.submit(fetch_json, f"https://api.exchange.coinbase.com/products/{sym}-USD/ticker", 6, 0)
            for sym in COINBASE_TARGETS
        }
        for sym, fut in futs.items():
            res = fut.result()
            ref_px = ticker_meta.get(sym, {}).get("price", 0.0)
            try:
                cb_px = float((res or {}).get("price") or 0.0)
            except (ValueError, TypeError):
                cb_px = 0.0
            if cb_px > 0 and ref_px > 0:
                prem = round(((cb_px - ref_px) / ref_px) * 100.0, 4)
                sig = "US_BUYING" if prem >= 0.02 else ("US_SELLING" if prem <= -0.02 else "NEUTRAL")
                items.append({
                    "symbol": sym,
                    "coinbaseUsd": round_price(cb_px),
                    "refUsdt": round_price(ref_px),
                    "premiumPct": prem,
                    "signal": sig,
                })
    btc_item = next((x for x in items if x["symbol"] == "BTC"), None)
    return {
        "status": "LIVE" if items else "UNAVAILABLE",
        "refSource": ref_source,
        "btcPremiumPct": btc_item["premiumPct"] if btc_item else None,
        "items": items,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect GOAT V2 Market Breadth, RRG, RS Leaders, Stat-Arb Pairs & East-West Flow JSON.")
    parser.add_argument("--out-dir", required=True, help="Output directory for breadth-pairs.json")
    parser.add_argument("--top-coins", type=int, default=120, help="Top liquid CEX spot coins to scan")
    args = parser.parse_args()

    t0 = time.time()
    now_ms = int(t0 * 1000)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[breadth-pairs-v2] Fetching Top {args.top_coins} spot universe + bulk Perp telemetry...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        uni_fut = pool.submit(fetch_top_universe, args.top_coins)
        perp_fut = pool.submit(fetch_perp_telemetry_map)
        universe, ref_source = uni_fut.result()
        perp_map = perp_fut.result()

    symbols_1d = sorted(universe.keys())
    core_pair_symbols = {s for a, b, _ in FIXED_PAIRS for s in (a, b)}
    extra_dyn_symbols = select_dynamic_pair_symbols(universe, perp_map, core_pair_symbols, max_extra=10)
    pair_symbols = sorted(core_pair_symbols | set(extra_dyn_symbols))

    print(
        f"[breadth-pairs-v2] Fetching 1D(220) for {len(symbols_1d)} coins "
        f"& 4H(360) for {len(pair_symbols)} pair coins (core={len(core_pair_symbols)}, dyn={len(extra_dyn_symbols)})..."
    )
    klines_1d_closed: dict[str, list[dict[str, float]]] = {}
    klines_4h_closed: dict[str, list[dict[str, float]]] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futs_1d = {pool.submit(fetch_spot_klines, s, "1d", 220): s for s in symbols_1d}
        futs_4h = {pool.submit(fetch_spot_klines, s, "4h", 360): s for s in pair_symbols}
        for fut, sym in futs_1d.items():
            bars = strip_incomplete_bar(fut.result(), DAY_MS, now_ms)
            if bars:
                klines_1d_closed[sym] = bars
        for fut, sym in futs_4h.items():
            bars = strip_incomplete_bar(fut.result(), H4_MS, now_ms)
            if bars:
                klines_4h_closed[sym] = bars

    if "BTC" not in klines_1d_closed or len(klines_1d_closed["BTC"]) < 60:
        raise RuntimeError("Failed to collect BTC 1D closed klines required for Breadth/RRG benchmark.")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        kimchi_fut = pool.submit(fetch_kimchi_premium, universe, klines_1d_closed)
        cb_fut = pool.submit(fetch_coinbase_premium, universe, ref_source)
        kimchi = kimchi_fut.result()
        coinbase_prem = cb_fut.result()

    breadth = compute_breadth(klines_1d_closed, universe)
    rrg_sectors = compute_rrg_sectors(klines_1d_closed, universe)
    rs_leaders, universe_compact, btc_beta_map = compute_rs_leaders_and_universe(
        klines_1d_closed, universe, perp_map, top_n=30, compact_limit=100
    )
    pairs = compute_pairs_stat_arb(klines_4h_closed, universe, perp_map, btc_beta_map, max_dynamic=12)

    quality = "FULL" if (breadth["universeSize"] >= 60 and len(pairs) >= 12) else "DEGRADED"
    # Note: botHints intentionally omitted from public feed JSON (computed privately in Worker).
    payload: dict[str, Any] = {
        "schemaVersion": 2,
        "updatedAt": int(time.time() * 1000),
        "source": "kronos-feed",
        "telemetryQuality": quality,
        "breadth": breadth,
        "rrgSectors": rrg_sectors,
        "rsLeaders": rs_leaders,
        "pairs": pairs,
        "kimchi": kimchi,
        "coinbasePremium": coinbase_prem,
        "universeCompact": universe_compact,
    }

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size_kb = len(encoded.encode("utf-8")) / 1024.0
    if size_kb >= 145.0:
        payload["universeCompact"] = payload["universeCompact"][:70]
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

    valid_sa = sum(1 for p in pairs if p["classification"] == "STAT_ARB_VALID")
    elapsed = time.time() - t0
    print(
        f"[breadth-pairs-v2] Saved {out_path} ({size_kb:.1f} KB in {elapsed:.1f}s) | "
        f"Quality={quality} Alts={breadth['universeSize']} Score={breadth['breadthScore']} "
        f"Regime={breadth['regime']} Hist30d={len(breadth['history30d'])} "
        f"RRG={len(rrg_sectors)} RS={len(rs_leaders)} Compact={len(payload['universeCompact'])} "
        f"Pairs={len(pairs)}(ValidSA={valid_sa}) "
        f"Kimchi={kimchi['status']}({kimchi['btcPremiumPct']}%) "
        f"CB={coinbase_prem['status']}({coinbase_prem['btcPremiumPct']}%)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
