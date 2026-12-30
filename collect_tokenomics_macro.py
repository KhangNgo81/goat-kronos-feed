#!/usr/bin/env python3
"""
GOAT Crypto Hub — TAB-04 Tokenomics & Macro V2 Collector ($0/month)
Pure Python 3.11+ standard library implementation for GitHub Actions (zero extra pip deps).

Outputs:
  - tokenomics-macro.json (< 120 KB, schemaVersion=2, NO public botHints)
  - tokenomics-history.json (< 40 KB, 35-day rolling circSupply / price / perpOI / netLiqB)

Data Pillars:
  1. US Net Liquidity (Fed H.4.1 WALCL - Treasury FiscalData TGA - NY Fed ON RRP)
  2. TradFi Macro 5-Pillar Score (0-100): DXY, US10Y (bps), NDX, SPX, VIX, GOLD, HYG/IEF, TIP/IEF, USD/JPY
     + 30D BTC correlations (NDX, DXY, GOLD) + TradFi market state (OPEN/WEEKEND_FROZEN/HOLIDAY_FROZEN)
  3. US Spot ETF / Wall Street Weekend Gap (Fri 16:00 ET -> Mon 09:30 ET, DST-aware)
     + Legacy pre-29/05/2026 CME Gap S/R references (CME BTC moved 24/7 on May 29, 2026)
  4. Supply Shock & Overhang V2 (data/unlock_registry.json + CoinPaprika MCap/FDV + Gate/OKX FR/OI
     + pre-unlock 7D return + effective spot absorb days + Top 100 supplyOverhangCompact for TAB-07)
  5. Protocol Revenue & Value Accrual V2 (DefiLlama Fees/Revenue/dailyHoldersRevenue + FDV/Rev + Net Yield)
  6. Tiered DST-aware Event Blackout Calendar (data/macro_calendar.json, 2026-2028)
"""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_HISTORY_URL = (
    "https://raw.githubusercontent.com/KhangNgo81/goat-kronos-feed/feed/data/tokenomics-history.json"
)
HISTORY_RETENTION_DAYS = 35
DAY_MS = 86_400_000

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

PROTOCOL_MAP: list[dict[str, Any]] = [
    {"symbol": "HYPE", "name": "Hyperliquid", "category": "Perps L1", "parent": "parent#hyperliquid", "slugs": ["hyperliquid-perps", "hyperliquid-spot-orderbook", "hyperliquid-outcomes"], "chain": "Hyperliquid L1"},
    {"symbol": "AAVE", "name": "Aave", "category": "Lending", "parent": "parent#aave", "slugs": ["aave-v3", "aave-v4", "aave-v2"], "chain": None},
    {"symbol": "SOL", "name": "Solana", "category": "Layer 1", "parent": None, "slugs": ["solana"], "chain": "Solana"},
    {"symbol": "ETH", "name": "Ethereum", "category": "Layer 1", "parent": None, "slugs": ["ethereum"], "chain": "Ethereum"},
    {"symbol": "TRX", "name": "Tron", "category": "Layer 1", "parent": None, "slugs": ["tron"], "chain": "Tron"},
    {"symbol": "BNB", "name": "BNB Chain", "category": "Layer 1", "parent": None, "slugs": ["bsc"], "chain": "BSC"},
    {"symbol": "SUI", "name": "Sui", "category": "Layer 1", "parent": None, "slugs": ["sui", "sui-foundation"], "chain": "Sui"},
    {"symbol": "AVAX", "name": "Avalanche", "category": "Layer 1", "parent": None, "slugs": ["avalanche"], "chain": "Avalanche"},
    {"symbol": "ARB", "name": "Arbitrum", "category": "Layer 2", "parent": None, "slugs": ["arbitrum"], "chain": "Arbitrum"},
    {"symbol": "OP", "name": "Optimism", "category": "Layer 2", "parent": None, "slugs": ["op-mainnet"], "chain": "OP Mainnet"},
    {"symbol": "UNI", "name": "Uniswap", "category": "DEX", "parent": "parent#uniswap", "slugs": ["uniswap-v3", "uniswap-v4", "uniswap-v2"], "chain": None},
    {"symbol": "RAY", "name": "Raydium", "category": "DEX", "parent": "parent#raydium", "slugs": ["raydium-amm", "launchlab"], "chain": None},
    {"symbol": "JUP", "name": "Jupiter", "category": "DEX / Perps", "parent": "parent#jupiter", "slugs": ["jupiter-aggregator", "jupiter-perpetual-exchange", "jupiter-lend", "jupiter-vrfd"], "chain": None},
    {"symbol": "CAKE", "name": "PancakeSwap", "category": "DEX", "parent": "parent#pancakeswap", "slugs": ["pancakeswap-amm", "pancakeswap-amm-v3", "pancakeswap-infinity", "pancakeswap-stableswap", "pancakeswap-prediction"], "chain": None},
    {"symbol": "AERO", "name": "Aerodrome", "category": "DEX", "parent": None, "slugs": ["aero-slipstream", "aero-basic", "aerodrome-slipstream", "aerodrome-v1"], "chain": None},
    {"symbol": "SKY", "name": "Sky (Maker)", "category": "CDP / RWA", "parent": "parent#maker", "slugs": ["sky-lending", "sky-money"], "chain": None},
    {"symbol": "ENA", "name": "Ethena", "category": "Synthetic USD", "parent": "parent#ethena", "slugs": ["ethena-usde"], "chain": None},
    {"symbol": "LDO", "name": "Lido", "category": "Liquid Staking", "parent": "parent#lido", "slugs": ["lido-liquid-staking"], "chain": None},
    {"symbol": "PENDLE", "name": "Pendle", "category": "Yield", "parent": "parent#pendle", "slugs": ["pendle-v2", "boros"], "chain": None},
    {"symbol": "GMX", "name": "GMX", "category": "Perps", "parent": "parent#gmx", "slugs": ["gmx-solana", "gmx-evm"], "chain": None},
    {"symbol": "CRV", "name": "Curve", "category": "DEX", "parent": "parent#curve-finance", "slugs": ["curve-dex", "crvusd"], "chain": None},
    {"symbol": "MORPHO", "name": "Morpho", "category": "Lending", "parent": "parent#morpho", "slugs": ["morpho-blue", "morpho-midnight"], "chain": None},
    {"symbol": "LINK", "name": "Chainlink", "category": "Oracle", "parent": "parent#chainlink", "slugs": ["chainlink-staking", "chainlink-requests"], "chain": None},
]

LEGACY_UNFILLED_CME_GAPS: list[dict[str, Any]] = [
    {"priceUsd": 77950.0, "createdDate": "2026-03-08", "direction": "DOWN", "note": "Historical pre-24/7 CME reference"},
    {"priceUsd": 62300.0, "createdDate": "2026-01-19", "direction": "UP", "note": "Historical pre-24/7 CME reference"},
]

EVENT_NOTES: dict[str, tuple[str, str]] = {
    "FOMC": (
        "Rate decision & Powell press conference (14:30-15:30 ET). Hard blackout held until T+105m.",
        "Quyết định lãi suất & họp báo Fed (14:30–15:30 ET). Khóa cứng tới T+105 phút.",
    ),
    "CPI": (
        "US CPI routinely whipsaws BTC 2-5% both ways. Hard blackout T-60m -> T+45m.",
        "CPI Mỹ thường quét râu 2 đầu BTC 2–5%. Khóa cứng T-60p → T+45p.",
    ),
    "NFP": (
        "US payrolls move DXY, yields, and crypto leverage simultaneously. Hard blackout T-60m -> T+45m.",
        "NFP tác động đồng thời DXY, lợi suất và đòn bẩy Crypto. Khóa cứng T-60p → T+45p.",
    ),
    "PCE": (
        "Fed's preferred inflation gauge. Hard blackout T-60m -> T+45m.",
        "Thước đo lạm phát ưa thích của Fed. Khóa cứng T-60p → T+45p.",
    ),
    "PPI": (
        "Leading producer inflation print — elevated volatility caution (0.5x cap).",
        "Lạm phát sản xuất PPI — cảnh báo biến động (giới hạn 0.5×).",
    ),
    "FOMC_MINUTES": (
        "FOMC minutes clarify policy dissent — elevated volatility caution (0.5x cap).",
        "Biên bản FOMC làm rõ quan điểm nội bộ Fed — giới hạn size 0.5×.",
    ),
    "BOJ_RATE": (
        "BoJ rate risk drives Yen Carry unwind shocks across NDX & BTC (0.5x cap).",
        "Rủi ro BoJ tháo chạy Yen Carry ảnh hưởng NDX & BTC (giới hạn size 0.5×).",
    ),
    "OPTIONS_EXPIRY": (
        "Monthly BTC/ETH options settle 08:00 UTC — elevated vol / pin risk (0.5x cap).",
        "Đáo hạn quyền chọn BTC/ETH lúc 08:00 UTC — chú ý Max Pain / Pin (giới hạn 0.5×).",
    ),
}

EVENT_WINDOWS: dict[str, tuple[str, int, int]] = {
    "FOMC": ("HARD_BLACKOUT", 90, 105),
    "CPI": ("HARD_BLACKOUT", 60, 45),
    "NFP": ("HARD_BLACKOUT", 60, 45),
    "PCE": ("HARD_BLACKOUT", 60, 45),
    "PPI": ("ELEVATED_VOL", 45, 45),
    "FOMC_MINUTES": ("ELEVATED_VOL", 45, 45),
    "BOJ_RATE": ("ELEVATED_VOL", 45, 45),
    "OPTIONS_EXPIRY": ("ELEVATED_VOL", 60, 30),
}

RECIPIENT_WEIGHTS: dict[str, float] = {
    "VC_INVESTOR": 1.0,
    "TEAM_ADVISOR": 0.85,
    "ECOSYSTEM": 0.30,
    "STAKING": 0.20,
}

TRADFI_SPECS: list[dict[str, str]] = [
    {"id": "DXY", "label": "US Dollar Index", "symbol": "DX-Y.NYB", "unit": "index"},
    {"id": "US10Y", "label": "US 10Y Yield", "symbol": "^TNX", "unit": "pct"},
    {"id": "NDX", "label": "Nasdaq Composite", "symbol": "^IXIC", "unit": "index"},
    {"id": "SPX", "label": "S&P 500", "symbol": "^GSPC", "unit": "index"},
    {"id": "VIX", "label": "CBOE VIX", "symbol": "^VIX", "unit": "index"},
    {"id": "GOLD", "label": "Gold (XAU/USD)", "symbol": "GC=F", "unit": "usd"},
    {"id": "USDJPY", "label": "USD / JPY", "symbol": "JPY=X", "unit": "fx"},
]


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def round_num(val: float, digits: int = 2) -> float:
    if not math.isfinite(val):
        return 0.0
    return round(val, digits)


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


def fetch_text(url: str, timeout: int = 8, retries: int = 1) -> str | None:
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json,text/html,text/csv,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    continue
                return resp.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
    return None


def fetch_json(url: str, timeout: int = 8, retries: int = 1) -> Any:
    raw = fetch_text(url, timeout=timeout, retries=retries)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def _nth_sunday(year: int, month: int, n: int) -> int:
    # Return day-of-month for the n-th Sunday (1-indexed)
    first_weekday = date(year, month, 1).weekday()  # Mon=0 .. Sun=6
    first_sunday = 1 + (6 - first_weekday) % 7
    return first_sunday + (n - 1) * 7


def us_eastern_offset_hours(dt_utc: datetime) -> int:
    """Statutory US DST (pure stdlib, works on Windows & Linux without tzdata)."""
    y = dt_utc.year
    dst_start = datetime(y, 3, _nth_sunday(y, 3, 2), 7, 0, tzinfo=timezone.utc)
    dst_end = datetime(y, 11, _nth_sunday(y, 11, 1), 6, 0, tzinfo=timezone.utc)
    dt_aware = dt_utc if dt_utc.tzinfo else dt_utc.replace(tzinfo=timezone.utc)
    return -4 if (dst_start <= dt_aware < dst_end) else -5


def et_local_to_utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    """Convert America/New_York wall clock time to UTC datetime."""
    guess_est = datetime(year, month, day, hour, minute, tzinfo=timezone.utc) + timedelta(hours=5)
    offset = us_eastern_offset_hours(guess_est)
    # Re-check with chosen offset
    candidate = datetime(year, month, day, hour, minute, tzinfo=timezone.utc) - timedelta(hours=offset)
    if us_eastern_offset_hours(candidate) != offset:
        offset = us_eastern_offset_hours(candidate)
        candidate = datetime(year, month, day, hour, minute, tzinfo=timezone.utc) - timedelta(hours=offset)
    return candidate


def compute_ema(values: list[float], period: int = 20) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    k = 2.0 / (period + 1.0)
    seed_len = min(len(values), period)
    ema = sum(values[:seed_len]) / seed_len
    for v in values[seed_len:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def pct_change(closes: list[float], lookback: int) -> float:
    if len(closes) < 2:
        return 0.0
    idx = max(0, len(closes) - 1 - lookback)
    base = closes[idx]
    if base <= 0:
        return 0.0
    return (closes[-1] - base) / base * 100.0


def pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    n = min(len(xs), len(ys))
    if n < 12:
        return None
    x = xs[-n:]
    y = ys[-n:]
    mx = sum(x) / n
    my = sum(y) / n
    num = sum((a - mx) * (b - my) for a, b in zip(x, y))
    vx = sum((a - mx) ** 2 for a in x)
    vy = sum((b - my) ** 2 for b in y)
    denom = math.sqrt(vx * vy)
    if denom <= 1e-12:
        return None
    return clamp(num / denom, -1.0, 1.0)


# ---------------------------------------------------------------------------
# Rolling 35-Day History Persistence
# ---------------------------------------------------------------------------

def load_rolling_history(out_dir: Path, history_url: str) -> dict[str, Any]:
    local_hist = out_dir / "tokenomics-history.json"
    if local_hist.exists():
        try:
            data = json.loads(local_hist.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("daily"), dict):
                return data
        except Exception:  # noqa: BLE001
            pass
    remote = fetch_json(history_url, timeout=6, retries=0)
    if isinstance(remote, dict) and isinstance(remote.get("daily"), dict):
        return remote
    return {"version": 2, "daily": {}}


def compute_history_window_days(daily: dict[str, Any]) -> int:
    keys = sorted(k for k in daily.keys() if re.match(r"^\d{4}-\d{2}-\d{2}$", k))
    if len(keys) < 2:
        return 0
    try:
        d0 = date.fromisoformat(keys[0])
        d1 = date.fromisoformat(keys[-1])
        return max(0, (d1 - d0).days)
    except ValueError:
        return 0


def compute_symbol_dilution_and_oi(
    daily: dict[str, Any],
    symbol: str,
    circ_now: float,
    oi_now: float,
    today_key: str,
) -> tuple[float | None, int, str, float | None]:
    keys = sorted(k for k in daily.keys() if k < today_key and re.match(r"^\d{4}-\d{2}-\d{2}$", k))
    today_d = date.fromisoformat(today_key)
    ann_dil: float | None = None
    dil_days = 0
    dil_status = "WARMING_UP"
    oi_chg_7d: float | None = None

    # Find oldest snapshot with valid circSupply for dilution
    best_old_circ: tuple[int, float] | None = None
    for k in keys:
        entry = (daily.get(k) or {}).get("symbols", {}).get(symbol)
        if not isinstance(entry, dict):
            continue
        c_old = float(entry.get("c") or 0.0)
        if c_old > 0:
            span = (today_d - date.fromisoformat(k)).days
            if span >= 1:
                best_old_circ = (span, c_old)
                break
    if best_old_circ and circ_now > 0:
        span, c_old = best_old_circ
        dil_days = span
        if span >= 14:
            raw = ((circ_now / c_old) - 1.0) * (365.0 / span) * 100.0
            ann_dil = round_num(clamp(raw, -50.0, 200.0), 2)
            dil_status = "LIVE"
        else:
            dil_status = "WARMING_UP"
    elif circ_now <= 0:
        dil_status = "UNAVAILABLE"

    # Find snapshot nearest to 7 days ago for OI change
    if oi_now > 0 and keys:
        cands: list[tuple[int, float]] = []
        for k in keys:
            span = (today_d - date.fromisoformat(k)).days
            if 5 <= span <= 10:
                entry = (daily.get(k) or {}).get("symbols", {}).get(symbol)
                if isinstance(entry, dict):
                    o_old = float(entry.get("oi") or 0.0)
                    if o_old > 0:
                        cands.append((abs(span - 7), o_old))
        if cands:
            cands.sort(key=lambda x: x[0])
            oi_old = cands[0][1]
            oi_chg_7d = round_num(((oi_now - oi_old) / oi_old) * 100.0, 2)

    return ann_dil, dil_days, dil_status, oi_chg_7d


def update_and_save_history(
    out_dir: Path,
    history: dict[str, Any],
    today_key: str,
    net_liq_b: float | None,
    compact_symbols: dict[str, dict[str, float]],
) -> int:
    daily: dict[str, Any] = history.setdefault("daily", {})
    # Keep snapshots compact (max ~110 symbols, rounded)
    slim_syms: dict[str, dict[str, float]] = {}
    for sym, vals in compact_symbols.items():
        c_val = vals.get("c", 0.0)
        p_val = vals.get("p", 0.0)
        oi_val = vals.get("oi", 0.0)
        rec: dict[str, float] = {}
        if c_val > 0:
            rec["c"] = round(c_val, 0) if c_val >= 1000 else round(c_val, 2)
        if p_val > 0:
            rec["p"] = round_price(p_val)
        if oi_val > 0:
            rec["oi"] = round(oi_val, 0)
        if rec:
            slim_syms[sym] = rec

    snap: dict[str, Any] = {"symbols": slim_syms}
    if net_liq_b is not None and net_liq_b > 0:
        snap["netLiqB"] = round_num(net_liq_b, 2)
    daily[today_key] = snap

    # Prune beyond retention
    cutoff = (date.fromisoformat(today_key) - timedelta(days=HISTORY_RETENTION_DAYS)).isoformat()
    for k in list(daily.keys()):
        if k < cutoff:
            del daily[k]

    history["version"] = 2
    out_path = out_dir / "tokenomics-history.json"
    serialized = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    out_path.write_text(serialized, encoding="utf-8")
    return compute_history_window_days(daily)


# ---------------------------------------------------------------------------
# US Net Liquidity Engine (Official US Gov APIs — zero FRED CSV timeout)
# ---------------------------------------------------------------------------

def _parse_h41_total_assets(html: str) -> tuple[float | None, float | None, str | None]:
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;|&#xa0;", " ", text)
    text = re.sub(r"\s+", " ", text)
    m_date = re.search(r"H\.4\.1\s*-\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})", text)
    as_of = None
    if m_date:
        try:
            as_of = datetime.strptime(m_date.group(1), "%B %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            as_of = None
    m_assets = re.search(
        r"Total assets\s*\(0\)\s*([\d,]+)\s*([+-])\s*([\d,]+)",
        text,
        re.IGNORECASE,
    )
    if not m_assets:
        return None, None, as_of
    val_m = float(m_assets.group(1).replace(",", ""))
    sign = 1.0 if m_assets.group(2) == "+" else -1.0
    chg_1w_m = sign * float(m_assets.group(3).replace(",", ""))
    return val_m, chg_1w_m, as_of


def _fetch_h41_near_date(target: date) -> float | None:
    # Probe target date then nearby weekdays (handles Wednesday/Thursday holiday shifts)
    for offset in (0, 1, -1, 2, -2, 3, -3, 4):
        d = target + timedelta(days=offset)
        url = f"https://www.federalreserve.gov/releases/h41/{d.strftime('%Y%m%d')}/h41.htm"
        html = fetch_text(url, timeout=6, retries=0)
        if not html or "Page Not Found" in html[:600]:
            continue
        val_m, _, _ = _parse_h41_total_assets(html)
        if val_m is not None and val_m > 1_000_000:
            return val_m
    return None


def _lookup_nearest_series(series: list[tuple[str, float]], target_iso: str, max_gap_days: int = 10) -> float | None:
    if not series:
        return None
    target_d = date.fromisoformat(target_iso)
    best: tuple[int, float] | None = None
    for d_str, val in series:
        try:
            gap = abs((date.fromisoformat(d_str) - target_d).days)
        except ValueError:
            continue
        if gap <= max_gap_days and (best is None or gap < best[0]):
            best = (gap, val)
    return best[1] if best else None


def _fetch_fred_json_optional(series_id: str, api_key: str) -> list[tuple[str, float]]:
    url = (
        f"https://api.stlouisfed.org/fred/series/observations"
        f"?series_id={series_id}&api_key={api_key}&file_type=json&sort_order=desc&limit=100"
    )
    data = fetch_json(url, timeout=6, retries=0)
    out: list[tuple[str, float]] = []
    if isinstance(data, dict):
        for obs in data.get("observations") or []:
            v = obs.get("value")
            if v and v != ".":
                try:
                    out.append((str(obs["date"]), float(v)))
                except (ValueError, KeyError):
                    continue
    return out


def collect_us_net_liquidity() -> dict[str, Any]:
    now_d = datetime.now(timezone.utc).date()
    sources: list[str] = []

    def _get_h41() -> tuple[float | None, float | None, str | None]:
        html = fetch_text("https://www.federalreserve.gov/releases/h41/current/h41.htm", timeout=8, retries=1)
        if not html:
            return None, None, None
        return _parse_h41_total_assets(html)

    def _get_tga() -> list[tuple[str, float]]:
        url = (
            "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/"
            "operating_cash_balance?filter=account_type:eq:Treasury%20General%20Account%20(TGA)%20Closing%20Balance"
            "&sort=-record_date&page[size]=100"
        )
        data = fetch_json(url, timeout=8, retries=1)
        out: list[tuple[str, float]] = []
        if isinstance(data, dict):
            for row in data.get("data") or []:
                d_str = str(row.get("record_date") or "")
                raw_val = row.get("open_today_bal")
                if raw_val in (None, "", "null"):
                    raw_val = row.get("close_today_bal")
                if d_str and raw_val not in (None, "", "null"):
                    try:
                        out.append((d_str, float(raw_val)))  # millions USD
                    except (ValueError, TypeError):
                        continue
        return out

    def _get_rrp() -> list[tuple[str, float]]:
        start = (now_d - timedelta(days=110)).isoformat()
        url = f"https://markets.newyorkfed.org/api/rp/reverserepo/propositions/search.json?startDate={start}"
        data = fetch_json(url, timeout=8, retries=1)
        out: list[tuple[str, float]] = []
        ops = (data or {}).get("repo", {}).get("operations", []) if isinstance(data, dict) else []
        for op in ops:
            d_str = str(op.get("operationDate") or "")
            amt = op.get("totalAmtAccepted")
            if d_str and amt is not None:
                try:
                    out.append((d_str, float(amt) / 1e9))  # billions USD
                except (ValueError, TypeError):
                    continue
        out.sort(key=lambda x: x[0], reverse=True)
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        f_h41 = ex.submit(_get_h41)
        f_tga = ex.submit(_get_tga)
        f_rrp = ex.submit(_get_rrp)
        walcl_m, walcl_1w_m, h41_date = f_h41.result()
        tga_series = f_tga.result()
        rrp_series = f_rrp.result()

    # Optional FRED official JSON API backup if user sets FRED_API_KEY
    fred_key = os.environ.get("FRED_API_KEY", "").strip()
    walcl_4w_m: float | None = None
    walcl_13w_m: float | None = None

    if walcl_m is not None:
        sources.append("fed-h41")
        ref_d = date.fromisoformat(h41_date) if h41_date else now_d
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            fw4 = ex.submit(_fetch_h41_near_date, ref_d - timedelta(days=28))
            fw13 = ex.submit(_fetch_h41_near_date, ref_d - timedelta(days=91))
            walcl_4w_m = fw4.result()
            walcl_13w_m = fw13.result()
    elif fred_key:
        w_fred = _fetch_fred_json_optional("WALCL", fred_key)
        if w_fred:
            sources.append("fred-api:WALCL")
            h41_date, walcl_m = w_fred[0]
            w1 = _lookup_nearest_series(w_fred, (date.fromisoformat(h41_date) - timedelta(days=7)).isoformat())
            walcl_1w_m = (walcl_m - w1) if w1 is not None else None
            walcl_4w_m = _lookup_nearest_series(w_fred, (date.fromisoformat(h41_date) - timedelta(days=28)).isoformat())
            walcl_13w_m = _lookup_nearest_series(w_fred, (date.fromisoformat(h41_date) - timedelta(days=91)).isoformat())

    if tga_series:
        sources.append("treasury-fiscaldata")
    elif fred_key:
        t_fred = _fetch_fred_json_optional("WTREGEN", fred_key)
        if t_fred:
            tga_series = t_fred
            sources.append("fred-api:WTREGEN")

    if rrp_series:
        sources.append("nyfed-rrp")
    elif fred_key:
        r_fred = _fetch_fred_json_optional("RRPONTSYD", fred_key)
        if r_fred:
            rrp_series = r_fred
            sources.append("fred-api:RRPONTSYD")

    if walcl_m is None or not tga_series or not rrp_series:
        return {
            "available": False,
            "netLiqB": 0.0,
            "walclB": 0.0,
            "tgaB": 0.0,
            "rrpB": 0.0,
            "delta1wB": None,
            "delta4wB": None,
            "delta13wB": None,
            "trend": "NEUTRAL",
            "asOfDate": h41_date or now_d.isoformat(),
            "sources": sources,
        }

    tga_date, tga_m = tga_series[0]
    rrp_date, rrp_b = rrp_series[0]
    as_of = max(h41_date or "", tga_date, rrp_date) or now_d.isoformat()
    ref_base_d = date.fromisoformat(as_of)

    walcl_b = walcl_m / 1000.0
    tga_b = tga_m / 1000.0
    net_liq_b = walcl_b - tga_b - rrp_b

    def _compute_delta(days_back: int, walcl_old_m: float | None) -> float | None:
        if walcl_old_m is None:
            return None
        tgt = (ref_base_d - timedelta(days=days_back)).isoformat()
        tga_old_m = _lookup_nearest_series(tga_series, tgt, max_gap_days=12)
        rrp_old_b = _lookup_nearest_series(rrp_series, tgt, max_gap_days=12)
        if tga_old_m is None or rrp_old_b is None:
            return None
        old_net = (walcl_old_m - tga_old_m) / 1000.0 - rrp_old_b
        return round_num(net_liq_b - old_net, 2)

    walcl_1w_old_m = (walcl_m - walcl_1w_m) if walcl_1w_m is not None else None
    delta_1w = _compute_delta(7, walcl_1w_old_m)
    delta_4w = _compute_delta(28, walcl_4w_m)
    delta_13w = _compute_delta(91, walcl_13w_m)

    if delta_4w is not None and (delta_4w >= 40.0 or (delta_4w >= 15.0 and (delta_13w or 0.0) >= 50.0)):
        trend = "EXPANDING"
    elif delta_4w is not None and (delta_4w <= -40.0 or (delta_4w <= -15.0 and (delta_13w or 0.0) <= -50.0)):
        trend = "CONTRACTING"
    else:
        trend = "NEUTRAL"

    return {
        "available": True,
        "netLiqB": round_num(net_liq_b, 2),
        "walclB": round_num(walcl_b, 2),
        "tgaB": round_num(tga_b, 2),
        "rrpB": round_num(rrp_b, 2),
        "delta1wB": delta_1w,
        "delta4wB": delta_4w,
        "delta13wB": delta_13w,
        "trend": trend,
        "asOfDate": as_of,
        "sources": sources,
    }


# ---------------------------------------------------------------------------
# TradFi Quotes, Real-Time ETF Proxies & 30D Correlations
# ---------------------------------------------------------------------------

def fetch_yahoo_dated_series(symbol: str, host_idx: int = 0) -> tuple[list[tuple[str, float]] | None, int | None, str]:
    hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
    encoded = urllib.parse.quote(symbol, safe="")
    for offset in range(2):
        host = hosts[(host_idx + offset) % 2]
        url = f"https://{host}/v8/finance/chart/{encoded}?range=3mo&interval=1d"
        data = fetch_json(url, timeout=7, retries=0)
        try:
            res = data["chart"]["result"][0]
            timestamps = res.get("timestamp") or []
            raw_closes = res["indicators"]["quote"][0].get("close") or []
            by_date: dict[str, float] = {}
            for ts, c in zip(timestamps, raw_closes):
                if ts is None or c is None:
                    continue
                val = float(c)
                if val > 0:
                    d_key = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
                    by_date[d_key] = val
            series = sorted(by_date.items(), key=lambda x: x[0])
            meta = res.get("meta") or {}
            reg_px = meta.get("regularMarketPrice")
            reg_ts = meta.get("regularMarketTime")
            if reg_px is not None and float(reg_px) > 0 and series:
                series[-1] = (series[-1][0], float(reg_px))
            if len(series) >= 2:
                return series, int(reg_ts) if reg_ts else None, f"yahoo:{host.split('.')[0]}"
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.25)
    return None, None, "unavailable"


def align_ratio_series(
    num_s: list[tuple[str, float]] | None,
    den_s: list[tuple[str, float]] | None,
) -> list[tuple[str, float]] | None:
    if not num_s or not den_s:
        return None
    den_map = dict(den_s)
    out = [(d, v / den_map[d]) for d, v in num_s if d in den_map and den_map[d] > 0 and v > 0]
    return out if len(out) >= 5 else None


def fetch_spot_klines_1d(symbol: str, limit: int = 65) -> list[tuple[int, float]]:
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}USDT&interval=1d&limit={limit}"
    data = fetch_json(url, timeout=7, retries=1)
    out: list[tuple[int, float]] = []
    if isinstance(data, list) and data:
        for row in data:
            try:
                out.append((int(row[0]), float(row[4])))
            except Exception:  # noqa: BLE001
                continue
        if len(out) >= 2:
            return out
    okx = fetch_json(
        f"https://www.okx.com/api/v5/market/candles?instId={symbol}-USDT&bar=1D&limit={limit}",
        timeout=7,
        retries=0,
    )
    if isinstance(okx, dict) and okx.get("code") == "0" and isinstance(okx.get("data"), list):
        for row in reversed(okx["data"]):
            try:
                out.append((int(row[0]), float(row[4])))
            except Exception:  # noqa: BLE001
                continue
    return out


def fetch_btc_klines_1h(limit: int = 200) -> tuple[list[dict[str, float]], str]:
    url = f"https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1h&limit={limit}"
    data = fetch_json(url, timeout=8, retries=1)
    bars: list[dict[str, float]] = []
    if isinstance(data, list) and len(data) >= 24:
        for row in data:
            try:
                bars.append({
                    "ts": float(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                })
            except Exception:  # noqa: BLE001
                continue
        if len(bars) >= 24:
            return bars, "binance-vision"

    okx = fetch_json(
        f"https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=1H&limit={min(limit, 200)}",
        timeout=8,
        retries=0,
    )
    if isinstance(okx, dict) and okx.get("code") == "0" and isinstance(okx.get("data"), list):
        for row in reversed(okx["data"]):
            try:
                bars.append({
                    "ts": float(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                })
            except Exception:  # noqa: BLE001
                continue
        if len(bars) >= 24:
            return bars, "okx"
    return [], "unavailable"


def detect_market_state(now_ms: int, latest_eq_ts_sec: int | None) -> str:
    now_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    offset = us_eastern_offset_hours(now_utc)
    now_et = now_utc + timedelta(hours=offset)
    wd = now_et.weekday()  # Mon=0 .. Sun=6
    hm = now_et.hour * 60 + now_et.minute
    if wd == 5:
        return "WEEKEND_FROZEN"
    if wd == 4 and hm >= 17 * 60:
        return "WEEKEND_FROZEN"
    if wd == 6 and hm < 18 * 60:
        return "WEEKEND_FROZEN"
    if latest_eq_ts_sec is not None:
        age_hours = (now_ms / 1000.0 - latest_eq_ts_sec) / 3600.0
        if wd < 5 and age_hours > 36.0:
            return "HOLIDAY_FROZEN"
    return "OPEN"


def classify_crypto_impact(
    asset_id: str,
    chg_1d: float,
    chg_7d: float,
    above_ema20: bool,
    chg_7d_bps: float | None = None,
) -> str:
    if asset_id == "VIX":
        if chg_1d >= 6.0 or chg_7d >= 12.0:
            return "BEARISH"
        if chg_1d <= -5.0 or chg_7d <= -10.0:
            return "BULLISH"
        return "NEUTRAL"
    if asset_id == "US10Y":
        bps7 = chg_7d_bps if chg_7d_bps is not None else 0.0
        if bps7 >= 15.0 or chg_7d >= 3.5:
            return "BEARISH"
        if bps7 <= -12.0 or chg_7d <= -2.5:
            return "BULLISH"
        return "NEUTRAL"
    if asset_id == "DXY":
        if chg_7d >= 0.9 or chg_1d >= 0.55:
            return "BEARISH"
        if chg_7d <= -0.6 or chg_1d <= -0.35:
            return "BULLISH"
        return "NEUTRAL"
    if asset_id in ("NDX", "SPX", "HYG_IEF"):
        if above_ema20 and chg_7d >= 0.3:
            return "BULLISH"
        if not above_ema20 and chg_7d <= -0.8:
            return "BEARISH"
        return "NEUTRAL"
    if asset_id == "USDJPY":
        if chg_7d <= -2.5:
            return "BEARISH"
        if chg_7d >= 2.0 and above_ema20:
            return "BULLISH"
        return "NEUTRAL"
    if asset_id == "TIP_IEF":
        if chg_7d >= 0.8:
            return "BULLISH"
        if chg_7d <= -0.8:
            return "BEARISH"
        return "NEUTRAL"
    if chg_7d >= 2.0:
        return "BULLISH"
    if chg_7d <= -2.5:
        return "BEARISH"
    return "NEUTRAL"


def build_asset_quote(
    aid: str,
    label: str,
    symbol: str,
    unit: str,
    series: list[tuple[str, float]] | None,
    src: str,
    now_ms: int,
) -> dict[str, Any]:
    if not series or len(series) < 2:
        return {
            "id": aid,
            "label": label,
            "symbol": symbol,
            "price": 0.0,
            "change1dPct": 0.0,
            "change7dPct": 0.0,
            "change30dPct": 0.0,
            "ema20": 0.0,
            "aboveEma20": False,
            "cryptoImpact": "NEUTRAL",
            "unit": unit,
            "source": "unavailable",
            "updatedAt": now_ms,
            "available": False,
        }
    closes = [v for _, v in series]
    if aid == "US10Y":
        closes = [c / 10.0 if c > 20.0 else c for c in closes]
    price = closes[-1]
    ema20 = compute_ema(closes, 20)
    above_ema20 = price >= ema20
    c1d = pct_change(closes, 1)
    c7d = pct_change(closes, 5)
    c30d = pct_change(closes, 21)

    bps1 = bps7 = bps30 = None
    if aid == "US10Y":
        bps1 = round_num((price - closes[max(0, len(closes) - 2)]) * 100.0, 1)
        bps7 = round_num((price - closes[max(0, len(closes) - 6)]) * 100.0, 1)
        bps30 = round_num((price - closes[max(0, len(closes) - 22)]) * 100.0, 1)

    digits = 4 if unit == "ratio" else 3 if aid == "US10Y" else 2
    rec: dict[str, Any] = {
        "id": aid,
        "label": label,
        "symbol": symbol,
        "price": round_num(price, digits),
        "change1dPct": round_num(c1d, 2),
        "change7dPct": round_num(c7d, 2),
        "change30dPct": round_num(c30d, 2),
        "ema20": round_num(ema20, digits),
        "aboveEma20": above_ema20,
        "cryptoImpact": classify_crypto_impact(aid, c1d, c7d, above_ema20, bps7),
        "unit": unit,
        "source": src,
        "updatedAt": now_ms,
        "available": True,
    }
    if bps7 is not None:
        rec["change1dBps"] = bps1
        rec["change7dBps"] = bps7
        rec["change30dBps"] = bps30
    return rec


def compute_log_return_corr(
    btc_by_date: dict[str, float],
    asset_series: list[tuple[str, float]] | None,
    window_days: int = 30,
) -> float | None:
    if not btc_by_date or not asset_series:
        return None
    common = [(d, btc_by_date[d], v) for d, v in asset_series if d in btc_by_date and btc_by_date[d] > 0 and v > 0]
    if len(common) < 16:
        return None
    common = common[-(window_days + 1):]
    rb: list[float] = []
    ra: list[float] = []
    for i in range(1, len(common)):
        rb.append(math.log(common[i][1] / common[i - 1][1]))
        ra.append(math.log(common[i][2] / common[i - 1][2]))
    c = pearson_corr(rb, ra)
    return round_num(c, 2) if c is not None else None


def collect_tradfi_macro(now_ms: int) -> dict[str, Any]:
    raw_series: dict[str, tuple[list[tuple[str, float]] | None, int | None, str]] = {}

    fetch_targets = [
        ("DXY", "DX-Y.NYB", 0),
        ("US10Y", "^TNX", 1),
        ("NDX", "^IXIC", 0),
        ("SPX", "^GSPC", 1),
        ("VIX", "^VIX", 0),
        ("GOLD", "GC=F", 1),
        ("USDJPY", "JPY=X", 0),
        ("HYG", "HYG", 1),
        ("IEF", "IEF", 0),
        ("TIP", "TIP", 1),
    ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = {key: ex.submit(fetch_yahoo_dated_series, sym, hidx) for key, sym, hidx in fetch_targets}
        f_net = ex.submit(collect_us_net_liquidity)
        f_btc = ex.submit(fetch_spot_klines_1d, "BTC", 65)
        for key, fut in futs.items():
            raw_series[key] = fut.result()
        net_liq = f_net.result()
        btc_1d = f_btc.result()

    # Gold PAXG backup
    gold_s, gold_ts, gold_src = raw_series["GOLD"]
    if gold_s is None:
        paxg = fetch_spot_klines_1d("PAXG", limit=60)
        if len(paxg) >= 5:
            gold_s = [(datetime.fromtimestamp(t / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"), c) for t, c in paxg]
            gold_src = "binance-paxg"
            raw_series["GOLD"] = (gold_s, gold_ts, gold_src)

    assets: list[dict[str, Any]] = []
    for spec in TRADFI_SPECS:
        aid = spec["id"]
        s, _, src = raw_series[aid]
        assets.append(build_asset_quote(aid, spec["label"], spec["symbol"], spec["unit"], s, src, now_ms))

    # Ratio proxies: HYG/IEF (credit stress) & TIP/IEF (real yield / breakeven inflation)
    hyg_s, _, hyg_src = raw_series["HYG"]
    ief_s, _, ief_src = raw_series["IEF"]
    tip_s, _, tip_src = raw_series["TIP"]

    hyg_ief_s = align_ratio_series(hyg_s, ief_s)
    tip_ief_s = align_ratio_series(tip_s, ief_s)
    assets.append(
        build_asset_quote(
            "HYG_IEF",
            "HY Credit (HYG/IEF)",
            "HYG/IEF",
            "ratio",
            hyg_ief_s,
            hyg_src if hyg_ief_s else "unavailable",
            now_ms,
        )
    )
    assets.append(
        build_asset_quote(
            "TIP_IEF",
            "Real Yield (TIP/IEF)",
            "TIP/IEF",
            "ratio",
            tip_ief_s,
            tip_src if tip_ief_s else "unavailable",
            now_ms,
        )
    )

    # BTC / Gold ratio
    btc_gold: dict[str, Any] | None = None
    gold_closes = [v for _, v in gold_s] if gold_s else []
    if btc_1d and gold_closes:
        btc_now = btc_1d[-1][1]
        gold_now = gold_closes[-1]
        if btc_now > 0 and gold_now > 0:
            btc_vals = [c for _, c in btc_1d]
            btc_7d = pct_change(btc_vals, 7)
            btc_30d = pct_change(btc_vals, 30)
            g_7d = pct_change(gold_closes, 5)
            g_30d = pct_change(gold_closes, 21)
            r_7d = ((1.0 + btc_7d / 100.0) / max(0.01, 1.0 + g_7d / 100.0) - 1.0) * 100.0
            r_30d = ((1.0 + btc_30d / 100.0) / max(0.01, 1.0 + g_30d / 100.0) - 1.0) * 100.0
            btc_gold = {
                "btcPriceUsd": round_num(btc_now, 2),
                "goldPriceUsd": round_num(gold_now, 2),
                "ratioOzPerBtc": round_num(btc_now / gold_now, 2),
                "change7dPct": round_num(r_7d, 2),
                "change30dPct": round_num(r_30d, 2),
            }

    # 30D Rolling Correlations
    btc_by_date = {
        datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"): px
        for ts, px in btc_1d
        if px > 0
    }
    corr_ndx = compute_log_return_corr(btc_by_date, raw_series["NDX"][0], 30)
    corr_dxy = compute_log_return_corr(btc_by_date, raw_series["DXY"][0], 30)
    corr_gold = compute_log_return_corr(btc_by_date, gold_s, 30)
    correlations = {
        "windowDays": 30,
        "corrBtcNdx": corr_ndx,
        "corrBtcDxy": corr_dxy,
        "corrBtcGold": corr_gold,
        "decoupledFromEquities": bool(corr_ndx is not None and corr_ndx < 0.25),
    }

    latest_eq_ts = raw_series["NDX"][1] or raw_series["SPX"][1]
    market_state = detect_market_state(now_ms, latest_eq_ts)

    # Extra credit stress check (14D HYG/IEF)
    hyg_ief_14d = pct_change([v for _, v in hyg_ief_s], 10) if hyg_ief_s else 0.0

    return compute_tradfi_macro_score_v2(
        assets=assets,
        btc_gold=btc_gold,
        net_liq=net_liq,
        correlations=correlations,
        market_state=market_state,
        hyg_ief_14d_pct=hyg_ief_14d,
    )


def compute_tradfi_macro_score_v2(
    assets: list[dict[str, Any]],
    btc_gold: dict[str, Any] | None,
    net_liq: dict[str, Any] | None,
    correlations: dict[str, Any] | None,
    market_state: str,
    hyg_ief_14d_pct: float = 0.0,
) -> dict[str, Any]:
    by_id = {a["id"]: a for a in assets if a.get("available")}
    drivers: list[str] = []
    drivers_vi: list[str] = []

    # 1) US Net Liquidity (0..20)
    p_netliq = 10
    if net_liq and net_liq.get("available"):
        d4 = net_liq.get("delta4wB")
        d13 = net_liq.get("delta13wB")
        if net_liq["trend"] == "EXPANDING":
            p_netliq = 20 if (d4 is not None and d4 >= 100.0) else 17
            drivers.append(f"US Net Liq expanding ({d4:+.0f}B 4W)")
            drivers_vi.append(f"Thanh khoản ròng Mỹ mở rộng ({d4:+.0f}B 4W)")
        elif net_liq["trend"] == "CONTRACTING":
            p_netliq = 2 if (d4 is not None and d4 <= -120.0) else 6
            drivers.append(f"US Net Liq contracting ({d4:+.0f}B 4W)")
            drivers_vi.append(f"Thanh khoản ròng Mỹ rút ({d4:+.0f}B 4W)")
        else:
            p_netliq = 12 if (d4 is not None and d4 >= 0) else 9
            if d13 is not None and d13 >= 60:
                p_netliq = min(20, p_netliq + 2)

    # 2) Credit & VIX Stress (0..25)
    vix = by_id.get("VIX")
    hy = by_id.get("HYG_IEF")
    p_vix_part = 10
    vp = float(vix["price"]) if vix else 18.0
    if vix:
        if vp < 14:
            p_vix_part = 18
        elif vp < 18:
            p_vix_part = 15
        elif vp < 22:
            p_vix_part = 9
        elif vp < 24:
            p_vix_part = 5
        elif vp < 30:
            p_vix_part = 2
        else:
            p_vix_part = 0
        if vp < 18:
            drivers.append(f"VIX calm ({vp:.1f})")
            drivers_vi.append(f"VIX êm ({vp:.1f})")
        elif vp >= 24:
            drivers.append(f"VIX spike ({vp:.1f})")
            drivers_vi.append(f"VIX báo động ({vp:.1f})")

    p_hy_part = 4
    credit_stress = False
    if hy:
        h7 = float(hy["change7dPct"])
        h14 = hyg_ief_14d_pct if hyg_ief_14d_pct != 0.0 else h7
        if h7 >= 0.4 and hy["aboveEma20"]:
            p_hy_part = 7
        elif h7 >= -0.4:
            p_hy_part = 5
        elif h7 >= -1.2:
            p_hy_part = 2
        else:
            p_hy_part = 0
        credit_stress = (h14 <= -2.0 or h7 <= -1.5) and (vp >= 20.0 if vix else True)
        if credit_stress:
            drivers.append(f"HY credit stress (HYG/IEF {h14:+.2f}% 14D)")
            drivers_vi.append(f"Rủi ro tín dụng HYG/IEF ({h14:+.2f}% 14D)")
    p_credit_vix = int(clamp(p_vix_part + p_hy_part, 0, 25))

    # 3) DXY & Real Yield / US10Y bps (0..25)
    dxy = by_id.get("DXY")
    y10 = by_id.get("US10Y")
    tip = by_id.get("TIP_IEF")
    jpy = by_id.get("USDJPY")

    p_dxy_part = 6
    if dxy:
        d7 = float(dxy["change7dPct"])
        if d7 <= -1.0:
            p_dxy_part = 12
            drivers.append(f"DXY weak ({d7:+.2f}% 7D)")
            drivers_vi.append(f"DXY yếu ({d7:+.2f}% 7D)")
        elif d7 <= -0.25:
            p_dxy_part = 9
        elif d7 <= 0.4:
            p_dxy_part = 7
        elif d7 <= 1.0:
            p_dxy_part = 4
        else:
            p_dxy_part = 1
            drivers.append(f"DXY surging ({d7:+.2f}% 7D)")
            drivers_vi.append(f"DXY tăng giật ({d7:+.2f}% 7D)")
        if not dxy["aboveEma20"]:
            p_dxy_part = min(12, p_dxy_part + 2)

    p_yld_part = 5
    y7_bps = 0.0
    if y10:
        if y10.get("change7dBps") is not None:
            y7_bps = float(y10["change7dBps"])
        else:
            y_now = float(y10["price"])
            y_pct = float(y10["change7dPct"])
            y_prev = y_now / max(0.01, 1.0 + y_pct / 100.0)
            y7_bps = (y_now - y_prev) * 100.0
        if y7_bps <= -15.0:
            p_yld_part = 10
        elif y7_bps <= 8.0:
            p_yld_part = 8
        elif y7_bps <= 18.0:
            p_yld_part = 5
        else:
            p_yld_part = 1
            drivers.append(f"US10Y jump ({y7_bps:+.0f} bps 7D)")
            drivers_vi.append(f"US10Y giật ({y7_bps:+.0f} bps 7D)")

    p_extra = 2
    yen_stress = False
    if tip:
        t7 = float(tip["change7dPct"])
        p_extra = 3 if t7 >= 0.4 else 1 if t7 <= -0.6 else 2
    if jpy:
        j7 = float(jpy["change7dPct"])
        if j7 <= -3.5 and (vp >= 20.0 if vix else True):
            yen_stress = True
            p_extra = 0
            drivers.append(f"Yen carry unwind (USD/JPY {j7:+.2f}% 5D)")
            drivers_vi.append(f"Tháo chạy Yen Carry (USD/JPY {j7:+.2f}% 5D)")
        elif j7 <= -2.5:
            p_extra = max(0, p_extra - 1)
    p_dxy_real = int(clamp(p_dxy_part + p_yld_part + p_extra, 0, 25))

    # 4) US Equities (0..20)
    ndx = by_id.get("NDX")
    spx = by_id.get("SPX")
    eq_ref = ndx or spx
    p_eq = 10
    if eq_ref:
        eq7 = float(eq_ref["change7dPct"])
        if eq_ref["aboveEma20"]:
            p_eq = 20 if eq7 >= 1.5 else 16 if eq7 >= 0 else 13
        else:
            p_eq = 6 if eq7 > -2.5 else 2
            drivers.append(f"{eq_ref['id']} below EMA20 ({eq7:+.2f}% 7D)")
            drivers_vi.append(f"{eq_ref['id']} dưới EMA20 ({eq7:+.2f}% 7D)")

    # 5) BTC/Gold Regime (0..10)
    p_gold = 5
    if btc_gold:
        r7 = float(btc_gold["change7dPct"])
        if r7 >= 3.0:
            p_gold = 10
        elif r7 >= 0.5:
            p_gold = 7
        elif r7 >= -2.5:
            p_gold = 5
        else:
            p_gold = 2

    score = int(round(clamp(p_netliq + p_credit_vix + p_dxy_real + p_eq + p_gold, 0, 100)))

    # Hard Risk-Off guardrails (using US10Y bps, NOT relative %!)
    if vix and vp >= 24.0:
        score = min(score, 38)
    if dxy and y10 and ndx and float(dxy["change7dPct"]) >= 1.2 and y7_bps >= 20.0 and not ndx["aboveEma20"]:
        score = min(score, 35)
    if credit_stress or yen_stress:
        score = min(score, 38)

    regime = "RISK_ON" if score >= 65 else "CAUTION" if score >= 40 else "RISK_OFF"
    if not drivers:
        drivers = ["Mixed TradFi signals — watching Net Liquidity, DXY & US10Y (bps)"]
        drivers_vi = ["Tín hiệu TradFi giằng co — theo dõi Net Liq, DXY & US10Y (bps)"]

    return {
        "score": score,
        "regime": regime,
        "defensiveMode": regime == "RISK_OFF",
        # Legacy mapped pillars kept for backward compatibility
        "pillars": {
            "vix": int(round(p_credit_vix * 30 / 25)),
            "dxy": int(round(p_dxy_part * 25 / 12)),
            "equities": int(round(p_eq * 25 / 20)),
            "yields": int(round(p_yld_part * 20 / 10)),
        },
        "pillarsV2": {
            "netLiquidity": int(p_netliq),
            "creditVix": int(p_credit_vix),
            "dxyRealYield": int(p_dxy_real),
            "equities": int(p_eq),
            "btcGold": int(p_gold),
        },
        "assets": assets,
        "btcGold": btc_gold,
        "netLiquidity": net_liq,
        "correlations": correlations,
        "marketState": market_state,
        "creditStressActive": credit_stress,
        "yenCarryStressActive": yen_stress,
        "drivers": drivers[:4],
        "driversVi": drivers_vi[:4],
    }


# ---------------------------------------------------------------------------
# US Spot ETF / Wall Street Weekend Gap (DST-aware, replaces CME 24/7)
# ---------------------------------------------------------------------------

def compute_institutional_weekend_gap(
    bars: list[dict[str, float]],
    now_ms: int,
    ref_source: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not bars:
        etf = {
            "fridayCloseEtPrice": 0.0,
            "fridayCloseTimestampMs": 0,
            "mondayOpenTimestampMs": 0,
            "btcNow": 0.0,
            "gapUsd": 0.0,
            "gapPct": 0.0,
            "direction": "FLAT",
            "status": "NO_GAP",
            "isWeekendSession": False,
            "filled": False,
            "filledAtMs": None,
            "referenceSource": "unavailable",
            "cme247Notice": True,
            "legacyUnfilledCmeGaps": LEGACY_UNFILLED_CME_GAPS,
        }
        legacy = {
            "cmeFridayClose": 0.0,
            "cmeCloseTimestampMs": 0,
            "btcNow": 0.0,
            "gapUsd": 0.0,
            "gapPct": 0.0,
            "direction": "FLAT",
            "status": "NO_GAP",
            "inSweetSpot": False,
            "isWeekendSession": False,
            "filled": False,
            "filledAtMs": None,
            "fillTargetPrice": 0.0,
            "referenceSource": "unavailable",
        }
        return etf, legacy

    # Find last completed Friday 15:00-16:00 ET bar (closes at Friday 16:00 ET)
    fri_bar: dict[str, float] | None = None
    fri_close_ts = 0
    mon_open_ts = 0
    for bar in reversed(bars):
        open_utc = datetime.fromtimestamp(bar["ts"] / 1000.0, tz=timezone.utc)
        off = us_eastern_offset_hours(open_utc)
        open_et = open_utc + timedelta(hours=off)
        if open_et.weekday() == 4 and open_et.hour == 15:
            close_ts = int(bar["ts"] + 3_600_000)
            if close_ts <= now_ms:
                fri_bar = bar
                fri_close_ts = close_ts
                mon_d = open_et.date() + timedelta(days=3)
                mon_open_utc = et_local_to_utc(mon_d.year, mon_d.month, mon_d.day, 9, 30)
                mon_open_ts = int(mon_open_utc.timestamp() * 1000)
                break

    if fri_bar is None:
        for bar in reversed(bars):
            open_utc = datetime.fromtimestamp(bar["ts"] / 1000.0, tz=timezone.utc)
            open_et = open_utc + timedelta(hours=us_eastern_offset_hours(open_utc))
            if open_et.weekday() == 4 and open_et.hour <= 15:
                fri_bar = bar
                fri_close_ts = int(bar["ts"] + 3_600_000)
                mon_d = open_et.date() + timedelta(days=3)
                mon_open_utc = et_local_to_utc(mon_d.year, mon_d.month, mon_d.day, 9, 30)
                mon_open_ts = int(mon_open_utc.timestamp() * 1000)
                break

    btc_now = float(bars[-1]["close"])
    if fri_bar is None or fri_bar["close"] <= 0:
        px = round_num(btc_now, 2)
        etf = {
            "fridayCloseEtPrice": px,
            "fridayCloseTimestampMs": now_ms,
            "mondayOpenTimestampMs": now_ms,
            "btcNow": px,
            "gapUsd": 0.0,
            "gapPct": 0.0,
            "direction": "FLAT",
            "status": "NO_GAP",
            "isWeekendSession": False,
            "filled": False,
            "filledAtMs": None,
            "referenceSource": f"us-etf-16et:{ref_source}",
            "cme247Notice": True,
            "legacyUnfilledCmeGaps": LEGACY_UNFILLED_CME_GAPS,
        }
        legacy = {
            "cmeFridayClose": px,
            "cmeCloseTimestampMs": now_ms,
            "btcNow": px,
            "gapUsd": 0.0,
            "gapPct": 0.0,
            "direction": "FLAT",
            "status": "NO_GAP",
            "inSweetSpot": False,
            "isWeekendSession": False,
            "filled": False,
            "filledAtMs": None,
            "fillTargetPrice": px,
            "referenceSource": f"us-etf-16et:{ref_source}",
        }
        return etf, legacy

    fri_close = float(fri_bar["close"])
    is_weekend = now_ms < mon_open_ts
    filled = False
    filled_at_ms: int | None = None
    if not is_weekend:
        for bar in bars:
            if bar["ts"] < mon_open_ts:
                continue
            if bar["low"] <= fri_close <= bar["high"]:
                filled = True
                filled_at_ms = int(bar["ts"])
                break

    gap_usd = btc_now - fri_close
    gap_pct = (gap_usd / fri_close) * 100.0
    abs_gap = abs(gap_pct)
    direction = "UP" if gap_pct > 0.05 else "DOWN" if gap_pct < -0.05 else "FLAT"

    if filled:
        etf_status = "FILLED"
        leg_status = "FILLED"
    elif abs_gap < 0.6:
        etf_status = "NO_GAP"
        leg_status = "NO_GAP"
    elif abs_gap > 3.0:
        etf_status = "MOMENTUM_CONTINUATION_RISK"
        leg_status = "BREAKAWAY_RISK"
    else:
        etf_status = "MEAN_REVERSION_CANDIDATE"
        leg_status = "FILLABLE_GAP"

    etf = {
        "fridayCloseEtPrice": round_num(fri_close, 2),
        "fridayCloseTimestampMs": fri_close_ts,
        "mondayOpenTimestampMs": mon_open_ts,
        "btcNow": round_num(btc_now, 2),
        "gapUsd": round_num(gap_usd, 2),
        "gapPct": round_num(gap_pct, 2),
        "direction": direction,
        "status": etf_status,
        "isWeekendSession": is_weekend,
        "filled": filled,
        "filledAtMs": filled_at_ms,
        "referenceSource": f"us-etf-16et:{ref_source}",
        "cme247Notice": True,
        "legacyUnfilledCmeGaps": LEGACY_UNFILLED_CME_GAPS,
    }
    legacy = {
        "cmeFridayClose": round_num(fri_close, 2),
        "cmeCloseTimestampMs": fri_close_ts,
        "btcNow": round_num(btc_now, 2),
        "gapUsd": round_num(gap_usd, 2),
        "gapPct": round_num(gap_pct, 2),
        "direction": direction,
        "status": leg_status,
        "inSweetSpot": bool(0.8 <= abs_gap <= 2.8 and not filled),
        "isWeekendSession": is_weekend,
        "filled": filled,
        "filledAtMs": filled_at_ms,
        "fillTargetPrice": round_num(fri_close, 2),
        "referenceSource": f"us-etf-16et:{ref_source}",
    }
    return etf, legacy


# ---------------------------------------------------------------------------
# Spot Tickers, CoinPaprika MCap/FDV, Bulk Perp FR/OI
# ---------------------------------------------------------------------------

def fetch_spot_tickers() -> dict[str, dict[str, float]]:
    tickers: dict[str, dict[str, float]] = {}
    bn = fetch_json("https://data-api.binance.vision/api/v3/ticker/24hr", timeout=10, retries=1)
    if isinstance(bn, list) and len(bn) > 50:
        for row in bn:
            sym_raw = str(row.get("symbol") or "")
            if not sym_raw.endswith("USDT"):
                continue
            base = sym_raw[:-4].upper()
            try:
                px = float(row.get("lastPrice") or 0.0)
                qvol = float(row.get("quoteVolume") or 0.0)
                chg = float(row.get("priceChangePercent") or 0.0)
            except (ValueError, TypeError):
                continue
            if px > 0:
                tickers[base] = {"price": px, "volume24h": qvol, "change24h": chg}

    okx = fetch_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT", timeout=8, retries=0)
    if isinstance(okx, dict) and okx.get("code") == "0" and isinstance(okx.get("data"), list):
        for row in okx["data"]:
            inst_id = str(row.get("instId") or "")
            if not inst_id.endswith("-USDT"):
                continue
            base = inst_id[:-5].upper()
            try:
                px = float(row.get("last") or 0.0)
                op = float(row.get("open24h") or 0.0)
                qvol = float(row.get("volCcy24h") or 0.0)
                chg = ((px - op) / op * 100.0) if op > 0 else 0.0
            except (ValueError, TypeError):
                continue
            if px > 0 and (base not in tickers or qvol > tickers[base]["volume24h"]):
                tickers[base] = {"price": px, "volume24h": qvol, "change24h": chg}
    return tickers


def fetch_market_caps_and_fdv() -> dict[str, dict[str, float]]:
    """Primary: CoinPaprika (2,000 coins, fast & free). Backup: CoinLore top 300."""
    caps: dict[str, dict[str, float]] = {}
    pap = fetch_json("https://api.coinpaprika.com/v1/tickers?quotes=USD", timeout=12, retries=1)
    if isinstance(pap, list) and len(pap) > 100:
        for row in pap:
            sym = str(row.get("symbol") or "").upper()
            if not sym:
                continue
            q = (row.get("quotes") or {}).get("USD") or {}
            try:
                px = float(q.get("price") or 0.0)
                mc = float(q.get("market_cap") or 0.0)
                vol = float(q.get("volume_24h") or 0.0)
                chg = float(q.get("percent_change_24h") or 0.0)
                max_sup = float(row.get("max_supply") or 0.0)
                tot_sup = float(row.get("total_supply") or 0.0)
                sup_ref = max_sup if max_sup > 0 else tot_sup
                fdv = (sup_ref * px) if (sup_ref > 0 and px > 0) else 0.0
                if mc > 0 and fdv > 0 and fdv < mc:
                    fdv = mc
                circ = (mc / px) if (mc > 0 and px > 0) else 0.0
            except (ValueError, TypeError):
                continue
            if mc > 0 and (sym not in caps or mc > caps[sym]["mcap"]):
                caps[sym] = {
                    "mcap": mc,
                    "fdv": fdv,
                    "circSupply": circ,
                    "price": px,
                    "vol24h": vol,
                    "change24h": chg,
                }

    # CoinLore fallback for any missing tickers
    if len(caps) < 50:
        for start in (0, 100, 200):
            data = fetch_json(f"https://api.coinlore.net/api/tickers/?start={start}&limit=100", timeout=8, retries=0)
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                continue
            for r in rows:
                sym = str(r.get("symbol") or "").upper()
                if not sym or sym in caps:
                    continue
                try:
                    mc = float(r.get("market_cap_usd") or 0.0)
                    px = float(r.get("price_usd") or 0.0)
                    vol = float(r.get("volume24") or 0.0)
                    chg = float(r.get("percent_change_24h") or 0.0)
                    tsup = float(r.get("tsupply") or r.get("msupply") or 0.0)
                    fdv = (tsup * px) if (tsup > 0 and px > 0) else 0.0
                    circ = (mc / px) if (mc > 0 and px > 0) else 0.0
                except (ValueError, TypeError):
                    continue
                if mc > 0:
                    caps[sym] = {
                        "mcap": mc,
                        "fdv": max(fdv, mc) if fdv > 0 else 0.0,
                        "circSupply": circ,
                        "price": px,
                        "vol24h": vol,
                        "change24h": chg,
                    }
    return caps


def fetch_bulk_perp_telemetry() -> dict[str, dict[str, float | bool]]:
    """Bulk Perp funding & OI from Gate Futures + OKX Swap (2 requests total)."""
    perps: dict[str, dict[str, float | bool]] = {}

    gate = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/tickers", timeout=9, retries=1)
    if isinstance(gate, list):
        for row in gate:
            contract = str(row.get("contract") or "")
            if not contract.endswith("_USDT"):
                continue
            sym = contract[:-5].upper()
            try:
                fr_raw = row.get("funding_rate")
                fr_pct = float(fr_raw) * 100.0 if fr_raw not in (None, "") else 0.0
                tot_sz = float(row.get("total_size") or 0.0)
                mult = float(row.get("quanto_multiplier") or 1.0)
                mark = float(row.get("mark_price") or row.get("last") or 0.0)
                oi_usd = tot_sz * mult * mark
            except (ValueError, TypeError):
                continue
            perps[sym] = {
                "funding8hPct": round_num(fr_pct, 4),
                "oiUsd": round_num(oi_usd, 0),
                "tradable": True,
            }

    okx_oi = fetch_json("https://www.okx.com/api/v5/public/open-interest?instType=SWAP", timeout=8, retries=0)
    if isinstance(okx_oi, dict) and okx_oi.get("code") == "0" and isinstance(okx_oi.get("data"), list):
        for row in okx_oi["data"]:
            inst = str(row.get("instId") or "")
            if not inst.endswith("-USDT-SWAP"):
                continue
            sym = inst[:-10].upper()
            try:
                oi_usd = float(row.get("oiUsd") or 0.0)
            except (ValueError, TypeError):
                continue
            if sym not in perps:
                perps[sym] = {
                    "funding8hPct": 0.0,
                    "oiUsd": round_num(oi_usd, 0),
                    "tradable": True,
                }
            elif oi_usd > float(perps[sym]["oiUsd"]):
                perps[sym]["oiUsd"] = round_num(oi_usd, 0)
    return perps


# ---------------------------------------------------------------------------
# Supply Shock & Overhang V2
# ---------------------------------------------------------------------------

def load_unlock_registry() -> list[dict[str, Any]]:
    path = DATA_DIR / "unlock_registry.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _resolve_unlock_event_dt(row: dict[str, Any], now_dt: datetime) -> datetime | None:
    # Skip expired vesting schedules
    end_str = row.get("endDate")
    if end_str:
        try:
            end_d = date.fromisoformat(str(end_str)[:10])
            if now_dt.date() > end_d + timedelta(days=3):
                return None
        except ValueError:
            pass

    stype = str(row.get("scheduleType") or "monthly")
    hour_utc = int(row.get("hourUtc") or 0)

    if stype == "one_off":
        iso = row.get("explicitDateIso")
        if not iso:
            return None
        try:
            return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        except ValueError:
            return None

    if stype == "annual":
        month = int(row.get("month") or 1)
        day = int(row.get("day") or 1)
        cands = []
        for y in (now_dt.year - 1, now_dt.year, now_dt.year + 1):
            last_day = calendar.monthrange(y, month)[1]
            cands.append(datetime(y, month, min(day, last_day), hour_utc, 0, 0, tzinfo=timezone.utc))
        in_win = [c for c in cands if -3.0 <= (c - now_dt).total_seconds() / 86400.0 <= 365.0]
        if in_win:
            in_win.sort(key=lambda c: (0 if -3.0 <= (c - now_dt).total_seconds() / 86400.0 <= 30.0 else 1, abs((c - now_dt).total_seconds())))
            return in_win[0]
        future = [c for c in cands if c >= now_dt]
        return future[0] if future else None

    # Monthly
    day = int(row.get("day") or 1)
    cands = []
    for delta in (-1, 0, 1):
        m = now_dt.month + delta
        y = now_dt.year
        if m < 1:
            m += 12
            y -= 1
        elif m > 12:
            m -= 12
            y += 1
        last_day = calendar.monthrange(y, m)[1]
        cands.append(datetime(y, m, min(day, last_day), hour_utc, 0, 0, tzinfo=timezone.utc))
    valid = [c for c in cands if -3.0 <= (c - now_dt).total_seconds() / 86400.0 <= 30.0]
    if valid:
        valid.sort(key=lambda c: (0 if c >= now_dt - timedelta(days=3) else 1, abs((c - now_dt).total_seconds())))
        return valid[0]
    future = [c for c in cands if c >= now_dt]
    return future[0] if future else cands[-1]


def classify_unlock_shock_v2(
    days_to_unlock: float,
    pct_circ: float,
    absorb_days: float | None,
    recipient_weight: float,
    pre_ret_7d: float | None,
    funding_8h_pct: float | None,
) -> tuple[str, str, str, str, bool]:
    eff_pct = pct_circ * recipient_weight
    abs_val = absorb_days if absorb_days is not None else 0.0

    if -3.0 <= days_to_unlock <= 0.0:
        confirmed = (
            pre_ret_7d is not None
            and pre_ret_7d <= -8.0
            and funding_8h_pct is not None
            and funding_8h_pct <= -0.005
        )
        if confirmed:
            return (
                "POST_UNLOCK_SQUEEZE_WATCH",
                "POST_UNLOCK_SQUEEZE",
                "T+0..T+3d with pre-dump <= -8% & negative funding — short squeeze confirmed watch.",
                "T+0..T+3 ngày kèm xả trước <= -8% & funding âm — xác nhận theo dõi ép Short.",
                True,
            )
        return (
            "POST_UNLOCK_ABSORBING",
            "ABSORBING_WAIT",
            "Unlocked T+0..T+3d — awaiting negative funding / pre-dump crowding before squeeze entry.",
            "Đã mở khóa T+0..T+3 — chưa đủ điều kiện ép Short (thiếu xả trước hoặc funding âm).",
            False,
        )

    if days_to_unlock <= 14.0 and (eff_pct >= 4.0 or pct_circ >= 5.0 or abs_val >= 2.0):
        return (
            "EXTREME_SHOCK",
            "AVOID_SPOT_PAIR_SHORT",
            "Extreme effective supply shock within 14d — avoid Spot, consider beta-hedged pair short.",
            "Sốc cung hiệu dụng cực đoan trong 14 ngày — tránh Spot, cân nhắc Pair Short.",
            False,
        )
    if days_to_unlock <= 30.0 and (eff_pct >= 2.0 or pct_circ >= 2.5 or abs_val >= 1.0):
        return (
            "HIGH_SHOCK",
            "REDUCE_SPOT_HEDGE",
            "High cliff unlock overhang — tighten Spot risk or hedge into event.",
            "Áp lực mở khóa cao — giảm tỷ trọng Spot hoặc phòng vệ trước giờ ra cung.",
            False,
        )
    if pct_circ >= 1.2 or abs_val >= 0.45:
        return (
            "MODERATE_WATCH",
            "MONITOR_ABSORPTION",
            "Moderate scheduled supply — track spot volume absorption.",
            "Cung mở khóa vừa phải — theo dõi lực hấp thụ của thanh khoản Spot.",
            False,
        )
    return (
        "LOW_IMPACT",
        "NEUTRAL_NOISE",
        "Small relative to float & daily spot turnover.",
        "Quy mô nhỏ so với cung lưu hành và thanh khoản Spot ngày.",
        False,
    )


def fetch_pre_unlock_returns(symbols: list[str], unlock_days_map: dict[str, float]) -> dict[str, float | None]:
    def _one(sym: str) -> tuple[str, float | None]:
        kl = fetch_spot_klines_1d(sym, limit=14)
        if len(kl) < 8:
            return sym, None
        closes = [c for _, c in kl]
        d = unlock_days_map.get(sym, 5.0)
        if -3.0 <= d <= 0.0:
            shift = min(max(0, int(round(abs(d)))), len(closes) - 8)
            end_idx = len(closes) - 1 - shift
            start_idx = max(0, end_idx - 7)
            base = closes[start_idx]
            ret = ((closes[end_idx] - base) / base * 100.0) if base > 0 else 0.0
        else:
            ret = pct_change(closes, 7)
        return sym, round_num(ret, 2)

    out: dict[str, float | None] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for sym, val in ex.map(_one, symbols):
            out[sym] = val
    return out


def collect_cliff_unlocks(
    tickers: dict[str, dict[str, float]],
    caps: dict[str, dict[str, float]],
    perps: dict[str, dict[str, float | bool]],
    daily_hist: dict[str, Any],
    now_ms: int,
    today_key: str,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float | None]]]:
    registry = load_unlock_registry()
    now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    nearest_by_sym: dict[str, dict[str, float | None]] = {}

    active_rows: list[tuple[dict[str, Any], datetime, float]] = []
    for row in registry:
        sym = str(row.get("symbol") or "").upper()
        if not sym:
            continue
        dt = _resolve_unlock_event_dt(row, now_dt)
        if dt is None:
            continue
        days = (dt.timestamp() * 1000.0 - now_ms) / float(DAY_MS)
        tk = tickers.get(sym, {})
        mc = caps.get(sym, {})
        px = float(tk.get("price") or mc.get("price") or 0.0)
        if px > 0 and days >= 0:
            mcap_est = max(float(mc.get("mcap") or row.get("fallbackMcap") or 0.0), px * float(row["tokens"]) * 4.0, 1.0)
            pct_est = (float(row["tokens"]) * px / mcap_est) * 100.0
            rw = float(row.get("recipientWeight") or RECIPIENT_WEIGHTS.get(str(row.get("recipientClass") or "VC_INVESTOR"), 1.0))
            if sym not in nearest_by_sym or days < float(nearest_by_sym[sym]["days"] or 9999):
                nearest_by_sym[sym] = {
                    "days": round_num(days, 1),
                    "pctCirc": round_num(pct_est, 2),
                    "weight": round_num(rw, 2),
                }
        if -3.0 <= days <= 30.0:
            active_rows.append((row, dt, days))

    # Fetch 7D pre-unlock returns for active symbols in parallel
    active_syms = list({str(r["symbol"]).upper() for r, _, _ in active_rows})
    days_map = {str(r["symbol"]).upper(): d for r, _, d in active_rows}
    pre_rets = fetch_pre_unlock_returns(active_syms, days_map) if active_syms else {}

    items: list[dict[str, Any]] = []
    for row, dt, days in active_rows:
        sym = str(row["symbol"]).upper()
        tk = tickers.get(sym, {})
        mc = caps.get(sym, {})
        px = float(tk.get("price") or mc.get("price") or 0.0)
        if px <= 0:
            continue

        raw_vol = float(tk.get("volume24h") or mc.get("vol24h") or 0.0)
        liq_unverified = raw_vol <= 0.0
        mcap = max(float(mc.get("mcap") or row.get("fallbackMcap") or 0.0), px * float(row["tokens"]) * 4.0, 1.0)
        fdv = float(mc.get("fdv") or 0.0) or None
        circ_supply = float(mc.get("circSupply") or (mcap / px if px > 0 else 0.0))
        float_pct = round_num(clamp((mcap / fdv) * 100.0, 0.0, 100.0), 1) if (fdv and fdv > 0) else None
        mc_fdv = round_num(clamp(mcap / fdv, 0.0, 1.0), 3) if (fdv and fdv > 0) else None

        rec_class = str(row.get("recipientClass") or "VC_INVESTOR")
        rec_weight = float(row.get("recipientWeight") or RECIPIENT_WEIGHTS.get(rec_class, 1.0))

        unlock_tokens = float(row["tokens"])
        unlock_usd = unlock_tokens * px
        pct_circ = (unlock_usd / mcap) * 100.0
        to_vol = (unlock_usd / raw_vol) if raw_vol > 0 else 0.0
        absorb_days = ((unlock_usd * rec_weight) / raw_vol) if raw_vol > 0 else None

        perp = perps.get(sym)
        perp_tradable = bool(perp and perp.get("tradable"))
        fr_pct = float(perp["funding8hPct"]) if perp_tradable else None
        oi_usd = float(perp["oiUsd"]) if perp_tradable else None

        ann_dil, dil_days, _, oi_chg_7d = compute_symbol_dilution_and_oi(
            daily_hist, sym, circ_supply, oi_usd or 0.0, today_key
        )

        pre_ret = pre_rets.get(sym)
        shock, phase, note, note_vi, sq_conf = classify_unlock_shock_v2(
            days, pct_circ, absorb_days, rec_weight, pre_ret, fr_pct
        )

        pre_short = bool(
            2.0 <= days <= 14.0
            and rec_class in ("VC_INVESTOR", "TEAM_ADVISOR")
            and (pct_circ >= 3.0 or (absorb_days is not None and absorb_days >= 1.5))
            and (fr_pct is None or fr_pct > -0.02)
            and perp_tradable
        )

        # Staleness check (> 90d since lastVerifiedAt)
        reg_stale = False
        lv = row.get("lastVerifiedAt")
        if lv:
            try:
                reg_stale = (now_dt.date() - date.fromisoformat(str(lv)[:10])).days > 90
            except ValueError:
                reg_stale = False

        ev_ms = int(dt.timestamp() * 1000)
        items.append({
            "id": f"reg-{sym}-{dt.strftime('%Y%m%d')}",
            "symbol": sym,
            "name": str(row.get("name") or sym),
            "unlockAtMs": ev_ms,
            "unlockDateIso": dt.isoformat().replace("+00:00", "Z"),
            "daysToUnlock": round_num(days, 1),
            "unlockTokens": round_num(unlock_tokens, 0),
            "unlockUsd": round_num(unlock_usd, 0),
            "priceUsd": round_price(px),
            "circMarketCapUsd": round_num(mcap, 0),
            "dailySpotVolUsd": round_num(raw_vol, 0),
            "unlockPctCirc": round_num(pct_circ, 2),
            "unlockToDailyVol": round_num(to_vol, 2),
            "shockLevel": shock,
            "actionPhase": phase,
            "category": str(row.get("category") or rec_class),
            "note": note,
            "noteVi": note_vi,
            "source": "scheduled_live_priced",
            "scheduleType": str(row.get("scheduleType") or "monthly"),
            "recipientClass": rec_class,
            "recipientWeight": round_num(rec_weight, 2),
            "effectiveAbsorbDays": round_num(absorb_days, 2) if absorb_days is not None else None,
            "liquidityUnverified": liq_unverified,
            "floatPct": float_pct,
            "mcFdvRatio": mc_fdv,
            "fdvUsd": round_num(fdv, 0) if fdv else None,
            "annDilutionPct": ann_dil,
            "dilutionWindowDays": dil_days,
            "preUnlockReturn7dPct": pre_ret,
            "funding8hPct": fr_pct,
            "perpOiUsd": oi_usd,
            "oiChange7dPct": oi_chg_7d,
            "perpTradable": perp_tradable,
            "squeezeConfirmed": sq_conf,
            "preUnlockShortCandidate": pre_short,
            "registryStale": reg_stale,
        })

    rank = {
        "EXTREME_SHOCK": 0,
        "POST_UNLOCK_SQUEEZE_WATCH": 1,
        "HIGH_SHOCK": 2,
        "POST_UNLOCK_ABSORBING": 3,
        "MODERATE_WATCH": 4,
        "LOW_IMPACT": 5,
    }
    items.sort(key=lambda x: (rank.get(x["shockLevel"], 9), abs(x["daysToUnlock"])))
    return items[:28], nearest_by_sym


# ---------------------------------------------------------------------------
# Protocol Revenue & Value Accrual V2
# ---------------------------------------------------------------------------

def compute_spot_quality_v2(
    fees_30d: float,
    revenue_30d: float,
    holders_rev_30d: float,
    fees_chg_30d_raw: float | None,
    tvl_usd: float,
    mcap_usd: float,
    fdv_usd: float | None,
    ann_dilution_pct: float | None,
    dilution_status: str,
) -> dict[str, Any]:
    val_denom = fdv_usd if (fdv_usd and fdv_usd > 0) else mcap_usd
    ann_pf = (mcap_usd / (fees_30d * 12.0)) if (mcap_usd > 0 and fees_30d > 10_000) else None
    ann_pr = (mcap_usd / (revenue_30d * 12.0)) if (mcap_usd > 0 and revenue_30d > 10_000) else None
    fdv_fees = (val_denom / (fees_30d * 12.0)) if (val_denom > 0 and fees_30d > 10_000) else None
    fdv_rev = (val_denom / (revenue_30d * 12.0)) if (val_denom > 0 and revenue_30d > 10_000) else None
    fdv_hrev = (val_denom / (holders_rev_30d * 12.0)) if (val_denom > 0 and holders_rev_30d > 10_000) else None

    rev_capture = clamp((revenue_30d / fees_30d) * 100.0, 0.0, 100.0) if (fees_30d > 0 and revenue_30d >= 0) else None
    val_capture = clamp((holders_rev_30d / fees_30d) * 100.0, 0.0, 100.0) if (fees_30d > 0 and holders_rev_30d >= 0) else None

    if holders_rev_30d > 0:
        accrual_type = "DIRECT_HOLDER"
    elif revenue_30d >= 2_000_000 and (rev_capture or 0.0) >= 15.0:
        accrual_type = "TREASURY_ACCRUAL"
    else:
        accrual_type = "NO_CAPTURE"

    holder_yield = round_num((holders_rev_30d * 12.0 / val_denom) * 100.0, 2) if (val_denom > 0 and holders_rev_30d > 0) else 0.0
    net_holder_yield: float | None = None
    if dilution_status == "LIVE" and ann_dilution_pct is not None:
        net_holder_yield = round_num(holder_yield - ann_dilution_pct, 2)

    # Winsorize 30D growth to avoid 1-month fad distortion
    chg_w = clamp(fees_chg_30d_raw, -60.0, 150.0) if fees_chg_30d_raw is not None else None

    score = 0.0
    # 1) Fees magnitude (0..20)
    if fees_30d >= 50_000_000:
        score += 20
    elif fees_30d >= 15_000_000:
        score += 16
    elif fees_30d >= 5_000_000:
        score += 12
    elif fees_30d >= 1_000_000:
        score += 8
    elif fees_30d >= 200_000:
        score += 4

    # 2) FDV Valuation (0..25) — prefer FDV/Rev, fallback FDV/Fees
    val_mult = fdv_rev if (fdv_rev is not None and fdv_rev > 0) else fdv_fees
    if val_mult is not None:
        if fdv_rev is not None and fdv_rev > 0:
            if val_mult <= 15:
                score += 25
            elif val_mult <= 30:
                score += 20
            elif val_mult <= 60:
                score += 14
            elif val_mult <= 120:
                score += 8
            elif val_mult <= 250:
                score += 4
        else:
            if val_mult <= 15:
                score += 18
            elif val_mult <= 30:
                score += 14
            elif val_mult <= 60:
                score += 9
            elif val_mult <= 120:
                score += 5

    # 3) Value Accrual 3-tier (0..25)
    if accrual_type == "DIRECT_HOLDER":
        vc = val_capture or 0.0
        if vc >= 40 or holder_yield >= 5.0:
            score += 25
        elif vc >= 15 or holder_yield >= 2.0:
            score += 20
        elif vc >= 5 or holder_yield >= 0.5:
            score += 15
        else:
            score += 11
    elif accrual_type == "TREASURY_ACCRUAL":
        rc = rev_capture or 0.0
        score += 18 if rc >= 25 else 14
    else:
        score += 0

    # 4) Winsorized 30D growth (0..15)
    if chg_w is not None:
        if chg_w >= 30:
            score += 15
        elif chg_w >= 10:
            score += 12
        elif chg_w >= -5:
            score += 9
        elif chg_w >= -25:
            score += 5
        else:
            score += 2
    else:
        score += 6

    # 5) TVL depth (0..15)
    if tvl_usd >= 5_000_000_000:
        score += 15
    elif tvl_usd >= 1_000_000_000:
        score += 12
    elif tvl_usd >= 300_000_000:
        score += 9
    elif tvl_usd >= 50_000_000:
        score += 5

    final_score = int(round(clamp(score, 0.0, 100.0)))
    # Tier guardrails
    if accrual_type == "NO_CAPTURE":
        final_score = min(final_score, 69)
    if net_holder_yield is not None and net_holder_yield <= -5.0:
        final_score = min(final_score, 72)

    tier = "A_TIER_VALUE" if final_score >= 75 else "SOLID_FUNDAMENTAL" if final_score >= 50 else "SPECULATIVE"

    return {
        "annualizedPF": round_num(ann_pf, 1) if ann_pf is not None else None,
        "annualizedPR": round_num(ann_pr, 1) if ann_pr is not None else None,
        "revenueCapturePct": round_num(rev_capture, 1) if rev_capture is not None else None,
        "valueCapturePct": round_num(val_capture, 1) if val_capture is not None else None,
        "valueAccrualType": accrual_type,
        "fdvToAnnFees": round_num(fdv_fees, 1) if fdv_fees is not None else None,
        "fdvToAnnRevenue": round_num(fdv_rev, 1) if fdv_rev is not None else None,
        "fdvToAnnHoldersRevenue": round_num(fdv_hrev, 1) if fdv_hrev is not None else None,
        "holderYieldPct": holder_yield,
        "netHolderYieldPct": net_holder_yield,
        "feesChange30dPct": round_num(chg_w, 2) if chg_w is not None else None,
        "feesChange30dRawPct": round_num(fees_chg_30d_raw, 2) if fees_chg_30d_raw is not None else None,
        "spotQualityScore": final_score,
        "tier": tier,
    }


def collect_protocol_fundamentals(
    tickers: dict[str, dict[str, float]],
    caps: dict[str, dict[str, float]],
    perps: dict[str, dict[str, float | bool]],
    daily_hist: dict[str, Any],
    today_key: str,
) -> list[dict[str, Any]]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        f_fees = ex.submit(fetch_json, "https://api.llama.fi/overview/fees?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true", 12, 1)
        f_rev = ex.submit(fetch_json, "https://api.llama.fi/overview/fees?dataType=dailyRevenue&excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true", 12, 0)
        f_hrev = ex.submit(fetch_json, "https://api.llama.fi/overview/fees?dataType=dailyHoldersRevenue&excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true", 12, 0)
        f_prots = ex.submit(fetch_json, "https://api.llama.fi/protocols", 12, 0)
        f_chains = ex.submit(fetch_json, "https://api.llama.fi/v2/chains", 10, 0)
        fees_resp = f_fees.result()
        rev_resp = f_rev.result()
        hrev_resp = f_hrev.result()
        prots_resp = f_prots.result()
        chains_resp = f_chains.result()

    fees_list = fees_resp.get("protocols", []) if isinstance(fees_resp, dict) else []
    rev_list = rev_resp.get("protocols", []) if isinstance(rev_resp, dict) else []
    hrev_list = hrev_resp.get("protocols", []) if isinstance(hrev_resp, dict) else []
    prots_list = prots_resp if isinstance(prots_resp, list) else []
    chains_map: dict[str, float] = {}
    if isinstance(chains_resp, list):
        for c in chains_resp:
            name = str(c.get("name") or "")
            if name:
                chains_map[name] = float(c.get("tvl") or 0.0)

    results: list[dict[str, Any]] = []
    for spec in PROTOCOL_MAP:
        sym = spec["symbol"]
        parent = spec["parent"]
        slug_set = set(spec["slugs"])
        chain_name = spec["chain"]

        def _matches(entry: dict[str, Any]) -> bool:
            ep = entry.get("parentProtocol")
            es = str(entry.get("slug") or "").lower()
            if parent and ep == parent:
                return True
            return es in slug_set

        f_hits = [p for p in fees_list if _matches(p)]
        r_hits = [p for p in rev_list if _matches(p)]
        h_hits = [p for p in hrev_list if _matches(p)]

        fees_24h = sum(float(p.get("total24h") or 0.0) for p in f_hits)
        fees_30d = sum(float(p.get("total30d") or 0.0) for p in f_hits)
        rev_30d = sum(float(p.get("total30d") or 0.0) for p in r_hits)
        hrev_30d = sum(float(p.get("total30d") or 0.0) for p in h_hits)

        w_sum = 0.0
        w_tot = 0.0
        for p in f_hits:
            t30 = float(p.get("total30d") or 0.0)
            chg = p.get("change_1m")
            if t30 > 0 and chg is not None:
                try:
                    w_sum += t30 * float(chg)
                    w_tot += t30
                except (ValueError, TypeError):
                    pass
        fees_chg_raw = (w_sum / w_tot) if w_tot > 0 else None

        if chain_name and chain_name in chains_map:
            tvl_usd = chains_map[chain_name]
        else:
            p_hits = [p for p in prots_list if _matches(p)]
            tvl_usd = sum(float(p.get("tvl") or 0.0) for p in p_hits)

        tk = tickers.get(sym, {})
        mc = caps.get(sym, {})
        px = float(tk.get("price") or mc.get("price") or 0.0)
        chg24 = float(tk.get("change24h") or mc.get("change24h") or 0.0)
        mcap_usd = float(mc.get("mcap") or 0.0)
        fdv_usd = float(mc.get("fdv") or 0.0) or None
        if mcap_usd <= 0:
            for p in prots_list:
                if _matches(p) and p.get("mcap"):
                    try:
                        mcap_usd = max(mcap_usd, float(p["mcap"]))
                    except (ValueError, TypeError):
                        pass

        if fees_30d <= 0 and tvl_usd <= 0:
            continue

        circ_sup = float(mc.get("circSupply") or (mcap_usd / px if px > 0 else 0.0))
        oi_usd = float((perps.get(sym) or {}).get("oiUsd") or 0.0)
        ann_dil, _, dil_status, _ = compute_symbol_dilution_and_oi(daily_hist, sym, circ_sup, oi_usd, today_key)
        float_pct = round_num(clamp((mcap_usd / fdv_usd) * 100.0, 0.0, 100.0), 1) if (fdv_usd and fdv_usd > 0) else None

        q = compute_spot_quality_v2(
            fees_30d=fees_30d,
            revenue_30d=rev_30d,
            holders_rev_30d=hrev_30d,
            fees_chg_30d_raw=fees_chg_raw,
            tvl_usd=tvl_usd,
            mcap_usd=mcap_usd,
            fdv_usd=fdv_usd,
            ann_dilution_pct=ann_dil,
            dilution_status=dil_status,
        )

        results.append({
            "symbol": sym,
            "name": spec["name"],
            "category": spec["category"],
            "priceUsd": round_price(px),
            "change24hPct": round_num(chg24, 2),
            "marketCapUsd": round_num(mcap_usd, 0),
            "fees24hUsd": round_num(fees_24h, 0),
            "fees30dUsd": round_num(fees_30d, 0),
            "revenue30dUsd": round_num(rev_30d, 0),
            "holdersRevenue30dUsd": round_num(hrev_30d, 0),
            "feesChange30dPct": q["feesChange30dPct"],
            "feesChange30dRawPct": q["feesChange30dRawPct"],
            "tvlUsd": round_num(tvl_usd, 0),
            "annualizedPF": q["annualizedPF"],
            "annualizedPR": q["annualizedPR"],
            "revenueCapturePct": q["revenueCapturePct"],
            "valueCapturePct": q["valueCapturePct"],
            "valueAccrualType": q["valueAccrualType"],
            "fdvUsd": round_num(fdv_usd, 0) if fdv_usd else None,
            "floatPct": float_pct,
            "fdvToAnnFees": q["fdvToAnnFees"],
            "fdvToAnnRevenue": q["fdvToAnnRevenue"],
            "fdvToAnnHoldersRevenue": q["fdvToAnnHoldersRevenue"],
            "holderYieldPct": q["holderYieldPct"],
            "annDilutionPct": ann_dil,
            "netHolderYieldPct": q["netHolderYieldPct"],
            "dilutionStatus": dil_status,
            "spotQualityScore": q["spotQualityScore"],
            "tier": q["tier"],
        })

    results.sort(key=lambda x: (x["spotQualityScore"], x["holdersRevenue30dUsd"], x["fees30dUsd"]), reverse=True)
    return results


def build_supply_overhang_compact(
    tickers: dict[str, dict[str, float]],
    caps: dict[str, dict[str, float]],
    perps: dict[str, dict[str, float | bool]],
    daily_hist: dict[str, Any],
    nearest_unlocks: dict[str, dict[str, float | None]],
    protocols: list[dict[str, Any]],
    today_key: str,
    limit: int = 100,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]]]:
    proto_by_sym = {p["symbol"]: p for p in protocols}
    ranked = sorted(
        (
            (sym, info)
            for sym, info in tickers.items()
            if sym not in EXCLUDED_BASES
            and sym.isascii()
            and sym.isalnum()
            and not sym.endswith(("UP", "DOWN", "BEAR", "BULL"))
            and info.get("price", 0.0) > 0
            and info.get("volume24h", 0.0) > 0
        ),
        key=lambda kv: kv[1]["volume24h"],
        reverse=True,
    )[:limit]

    compact: list[dict[str, Any]] = []
    hist_syms: dict[str, dict[str, float]] = {}

    for sym, tk in ranked:
        mc = caps.get(sym, {})
        px = float(tk["price"])
        mcap = float(mc.get("mcap") or 0.0)
        fdv = float(mc.get("fdv") or 0.0) or None
        circ = float(mc.get("circSupply") or (mcap / px if (mcap > 0 and px > 0) else 0.0))
        float_pct = round_num(clamp((mcap / fdv) * 100.0, 0.0, 100.0), 1) if (mcap > 0 and fdv and fdv > 0) else None
        mc_fdv = round_num(clamp(mcap / fdv, 0.0, 1.0), 3) if (mcap > 0 and fdv and fdv > 0) else None
        oi_usd = float((perps.get(sym) or {}).get("oiUsd") or 0.0)
        ann_dil, _, _, _ = compute_symbol_dilution_and_oi(daily_hist, sym, circ, oi_usd, today_key)
        nu = nearest_unlocks.get(sym)
        pr = proto_by_sym.get(sym)

        compact.append({
            "symbol": sym,
            "priceUsd": round_price(px),
            "mcapUsd": round_num(mcap, 0),
            "fdvUsd": round_num(fdv, 0) if fdv else None,
            "floatPct": float_pct,
            "mcFdvRatio": mc_fdv,
            "annDilutionPct": ann_dil,
            "nextUnlockDays": nu["days"] if nu else None,
            "nextUnlockPctCirc": nu["pctCirc"] if nu else None,
            "nextUnlockRecipientWeight": nu["weight"] if nu else None,
            "protocolQualityScore": pr["spotQualityScore"] if pr else None,
            "valueAccrualType": pr["valueAccrualType"] if pr else None,
        })
        hist_syms[sym] = {"c": circ, "p": px, "oi": oi_usd}

    # Ensure registry unlock symbols are tracked in history even if outside Top 100 spot vol
    for sym in nearest_unlocks:
        if sym in hist_syms:
            continue
        mc = caps.get(sym, {})
        tk = tickers.get(sym, {})
        px = float(tk.get("price") or mc.get("price") or 0.0)
        mcap = float(mc.get("mcap") or 0.0)
        circ = float(mc.get("circSupply") or (mcap / px if (mcap > 0 and px > 0) else 0.0))
        oi_usd = float((perps.get(sym) or {}).get("oiUsd") or 0.0)
        if px > 0 or circ > 0:
            hist_syms[sym] = {"c": circ, "p": px, "oi": oi_usd}

    return compact, hist_syms


# ---------------------------------------------------------------------------
# Tiered DST-Aware Macro Calendar V2 (2026-2028 + weekday-safe rule fallback)
# ---------------------------------------------------------------------------

def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first_wd = date(year, month, 1).weekday()
    day = 1 + (weekday - first_wd) % 7 + (n - 1) * 7
    return date(year, month, day)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    last_d = calendar.monthrange(year, month)[1]
    d = date(year, month, last_d)
    diff = (d.weekday() - weekday) % 7
    return d - timedelta(days=diff)


def build_macro_calendar_v2(now_ms: int) -> list[dict[str, Any]]:
    path = DATA_DIR / "macro_calendar.json"
    raw_list: list[dict[str, Any]] = []
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                raw_list = loaded
        except Exception:  # noqa: BLE001
            pass

    events: list[dict[str, Any]] = []
    for row in raw_list:
        kind = str(row.get("kind") or "CPI")
        def_sev, win_b, win_a = EVENT_WINDOWS.get(kind, ("HARD_BLACKOUT", 60, 45))
        sev = str(row.get("severity") or def_sev)
        d_str = str(row.get("localDate") or "")
        t_str = str(row.get("localTime") or "08:30")
        tz_name = str(row.get("tz") or "America/New_York")
        if not d_str:
            continue
        y, m, d = [int(x) for x in d_str.split("-")]
        hh, mm = [int(x) for x in t_str.split(":")]
        if tz_name == "America/New_York":
            dt_utc = et_local_to_utc(y, m, d, hh, mm)
        else:
            dt_utc = datetime(y, m, d, hh, mm, tzinfo=timezone.utc)
        ts_ms = int(dt_utc.timestamp() * 1000)
        note, note_vi = EVENT_NOTES.get(kind, ("", ""))
        events.append({
            "id": str(row.get("id") or f"{kind.lower()}-{d_str}"),
            "kind": kind,
            "severity": sev,
            "title": str(row.get("title") or kind),
            "titleVi": str(row.get("titleVi") or kind),
            "timestampMs": ts_ms,
            "dateIso": dt_utc.isoformat().replace("+00:00", "Z"),
            "impact": "HIGH" if sev == "HARD_BLACKOUT" else "MEDIUM",
            "blackoutStartMs": ts_ms - win_b * 60_000,
            "blackoutEndMs": ts_ms + win_a * 60_000,
            "windowMinutesBefore": win_b,
            "windowMinutesAfter": win_a,
            "note": note,
            "noteVi": note_vi,
        })

    # Always include monthly Deribit Options Expiry (last Friday 08:00 UTC)
    now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    _, ex_b, ex_a = EVENT_WINDOWS["OPTIONS_EXPIRY"]
    for delta in (0, 1, 2, 3):
        m = now_dt.month + delta
        y = now_dt.year
        while m > 12:
            m -= 12
            y += 1
        fri_d = _last_weekday_of_month(y, m, 4)
        dt_utc = datetime(fri_d.year, fri_d.month, fri_d.day, 8, 0, tzinfo=timezone.utc)
        ts_ms = int(dt_utc.timestamp() * 1000)
        note, note_vi = EVENT_NOTES["OPTIONS_EXPIRY"]
        events.append({
            "id": f"expiry-{y}-{m:02d}",
            "kind": "OPTIONS_EXPIRY",
            "severity": "ELEVATED_VOL",
            "title": "Monthly BTC & ETH Options Expiry (08:00 UTC)",
            "titleVi": "Đáo hạn quyền chọn BTC & ETH hàng tháng (08:00 UTC)",
            "timestampMs": ts_ms,
            "dateIso": dt_utc.isoformat().replace("+00:00", "Z"),
            "impact": "MEDIUM",
            "blackoutStartMs": ts_ms - ex_b * 60_000,
            "blackoutEndMs": ts_ms + ex_a * 60_000,
            "windowMinutesBefore": ex_b,
            "windowMinutesAfter": ex_a,
            "note": note,
            "noteVi": note_vi,
        })

    cutoff = now_ms - 6 * 3_600_000
    future = [e for e in events if e["blackoutEndMs"] >= cutoff]

    # Post-2028 weekday-safe rule fallback (DST-aware)
    if len([e for e in future if e["kind"] in ("CPI", "FOMC", "NFP")]) < 2:
        for delta in (0, 1, 2):
            m = now_dt.month + delta
            y = now_dt.year
            while m > 12:
                m -= 12
                y += 1
            specs = [
                ("NFP", _nth_weekday_of_month(y, m, 4, 1), 8, 30, "US Non-Farm Payrolls (NFP)", "Bảng lương Phi Nông Nghiệp Mỹ (NFP)"),
                ("CPI", _nth_weekday_of_month(y, m, 2, 2), 8, 30, "US CPI Inflation Report", "Công bố lạm phát CPI Mỹ"),
                ("PCE", _last_weekday_of_month(y, m, 4), 8, 30, "US Core PCE Price Index", "Chỉ số lạm phát lõi PCE Mỹ"),
            ]
            if m in (1, 3, 5, 6, 7, 9, 11, 12):
                specs.append(("FOMC", _nth_weekday_of_month(y, m, 2, 3), 14, 0, "Fed FOMC Rate Decision & Press Conf", "Họp lãi suất Fed (FOMC) & họp báo"))
            for kind, d_obj, hh, mm, title, title_vi in specs:
                sev, win_b, win_a = EVENT_WINDOWS[kind]
                dt_utc = et_local_to_utc(d_obj.year, d_obj.month, d_obj.day, hh, mm)
                ts_ms = int(dt_utc.timestamp() * 1000)
                if ts_ms + win_a * 60_000 < cutoff:
                    continue
                note, note_vi = EVENT_NOTES[kind]
                future.append({
                    "id": f"rule-{kind.lower()}-{y}-{m:02d}",
                    "kind": kind,
                    "severity": sev,
                    "title": title,
                    "titleVi": title_vi,
                    "timestampMs": ts_ms,
                    "dateIso": dt_utc.isoformat().replace("+00:00", "Z"),
                    "impact": "HIGH",
                    "blackoutStartMs": ts_ms - win_b * 60_000,
                    "blackoutEndMs": ts_ms + win_a * 60_000,
                    "windowMinutesBefore": win_b,
                    "windowMinutesAfter": win_a,
                    "note": note,
                    "noteVi": note_vi,
                })

    future.sort(key=lambda x: x["timestampMs"])
    return future[:10]


def get_event_blackout_state_v2(now_ms: int, events: list[dict[str, Any]]) -> dict[str, Any]:
    hard_active = next(
        (ev for ev in events if ev.get("severity", "HARD_BLACKOUT") == "HARD_BLACKOUT" and ev["blackoutStartMs"] <= now_ms <= ev["blackoutEndMs"]),
        None,
    )
    vol_active = next(
        (ev for ev in events if ev.get("severity") == "ELEVATED_VOL" and ev["blackoutStartMs"] <= now_ms <= ev["blackoutEndMs"]),
        None,
    )
    next_ev = next((ev for ev in events if ev["timestampMs"] >= now_ms), None)

    if hard_active:
        mins_end = max(0, int(round((hard_active["blackoutEndMs"] - now_ms) / 60_000.0)))
        mins_next = int(round((hard_active["timestampMs"] - now_ms) / 60_000.0))
        end_utc = datetime.fromtimestamp(hard_active["blackoutEndMs"] / 1000.0, tz=timezone.utc)
        end_et = end_utc + timedelta(hours=us_eastern_offset_hours(end_utc))
        et_str = end_et.strftime("%H:%M ET")
        return {
            "status": "BLACKOUT_ACTIVE",
            "isBlackoutActive": True,
            "severity": "HARD_BLACKOUT",
            "sizeCapMultiplier": 0.0,
            "activeEvent": hard_active,
            "nextEvent": next_ev or hard_active,
            "minutesToNextEvent": mins_next,
            "minutesToBlackoutEnd": mins_end,
            "windowMinutesBefore": hard_active.get("windowMinutesBefore", 90),
            "windowMinutesAfter": hard_active.get("windowMinutesAfter", 45),
            "reasonEn": f"{hard_active['title']} until {et_str}",
            "reasonVi": f"{hard_active['titleVi']} tới {et_str}",
            "evaluatedAtMs": now_ms,
        }

    if vol_active:
        mins_end = max(0, int(round((vol_active["blackoutEndMs"] - now_ms) / 60_000.0)))
        mins_next = int(round((vol_active["timestampMs"] - now_ms) / 60_000.0))
        return {
            "status": "ELEVATED_VOL",
            "isBlackoutActive": False,
            "severity": "ELEVATED_VOL",
            "sizeCapMultiplier": 0.5,
            "activeEvent": vol_active,
            "nextEvent": next_ev or vol_active,
            "minutesToNextEvent": mins_next,
            "minutesToBlackoutEnd": mins_end,
            "windowMinutesBefore": vol_active.get("windowMinutesBefore", 45),
            "windowMinutesAfter": vol_active.get("windowMinutesAfter", 45),
            "reasonEn": f"Elevated vol ({vol_active['kind']}) — cap size 0.5x",
            "reasonVi": f"Biến động cao ({vol_active['kind']}) — giới hạn size 0.5×",
            "evaluatedAtMs": now_ms,
        }

    if next_ev:
        mins_to = int(round((next_ev["timestampMs"] - now_ms) / 60_000.0))
        wb = next_ev.get("windowMinutesBefore", 60)
        is_caution = next_ev.get("severity", "HARD_BLACKOUT") == "HARD_BLACKOUT" and wb < mins_to <= 240
        return {
            "status": "PRE_EVENT_CAUTION" if is_caution else "CLEAR",
            "isBlackoutActive": False,
            "severity": None,
            "sizeCapMultiplier": 0.75 if is_caution else 1.0,
            "activeEvent": None,
            "nextEvent": next_ev,
            "minutesToNextEvent": mins_to,
            "minutesToBlackoutEnd": None,
            "windowMinutesBefore": wb,
            "windowMinutesAfter": next_ev.get("windowMinutesAfter", 45),
            "reasonEn": f"Pre-event caution before {next_ev['kind']}" if is_caution else "Clear trading window",
            "reasonVi": f"Thận trọng trước {next_ev['kind']}" if is_caution else "Cửa sổ giao dịch an toàn",
            "evaluatedAtMs": now_ms,
        }

    return {
        "status": "CLEAR",
        "isBlackoutActive": False,
        "severity": None,
        "sizeCapMultiplier": 1.0,
        "activeEvent": None,
        "nextEvent": None,
        "minutesToNextEvent": None,
        "minutesToBlackoutEnd": None,
        "windowMinutesBefore": 60,
        "windowMinutesAfter": 45,
        "reasonEn": "Clear trading window",
        "reasonVi": "Cửa sổ giao dịch an toàn",
        "evaluatedAtMs": now_ms,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="GOAT TAB-04 Tokenomics & Macro V2 Collector")
    parser.add_argument("--out-dir", required=True, help="Output directory for tokenomics-macro.json & history")
    parser.add_argument("--history-url", default=DEFAULT_HISTORY_URL, help="Remote rolling history URL")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    now_ms = int(time.time() * 1000)
    today_key = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

    history = load_rolling_history(out_dir, args.history_url)
    daily_hist = history.get("daily", {})

    # Parallelize core independent batches
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        f_macro = ex.submit(collect_tradfi_macro, now_ms)
        f_btc1h = ex.submit(fetch_btc_klines_1h, 200)
        f_tickers = ex.submit(fetch_spot_tickers)
        f_caps = ex.submit(fetch_market_caps_and_fdv)
        f_perps = ex.submit(fetch_bulk_perp_telemetry)
        tradfi_macro = f_macro.result()
        btc_1h, gap_src = f_btc1h.result()
        tickers = f_tickers.result()
        caps = f_caps.result()
        perps = f_perps.result()

    etf_gap, legacy_cme = compute_institutional_weekend_gap(btc_1h, now_ms, gap_src)
    unlocks, nearest_unlocks = collect_cliff_unlocks(tickers, caps, perps, daily_hist, now_ms, today_key)
    protocols = collect_protocol_fundamentals(tickers, caps, perps, daily_hist, today_key)
    supply_compact, hist_syms = build_supply_overhang_compact(
        tickers, caps, perps, daily_hist, nearest_unlocks, protocols, today_key, limit=100
    )

    net_liq_b = (tradfi_macro.get("netLiquidity") or {}).get("netLiqB")
    history_window_days = update_and_save_history(
        out_dir, history, today_key, net_liq_b if (tradfi_macro.get("netLiquidity") or {}).get("available") else None, hist_syms
    )

    upcoming_events = build_macro_calendar_v2(now_ms)
    event_blackout = get_event_blackout_state_v2(now_ms, upcoming_events)

    avail_assets = sum(1 for a in tradfi_macro["assets"] if a.get("available"))
    quality = "FULL" if (avail_assets >= 4 and len(protocols) >= 15 and len(unlocks) >= 10) else (
        "LIVE_EDGE" if (avail_assets >= 1 or len(protocols) >= 3) else "DEGRADED"
    )

    # IMPORTANT: botHints intentionally OMITTED from public JSON (computed privately inside CF Worker).
    payload = {
        "schemaVersion": 2,
        "updatedAt": now_ms,
        "source": "kronos-feed",
        "telemetryQuality": quality,
        "historyWindowDays": history_window_days,
        "tradfiMacro": tradfi_macro,
        "cmeGap": legacy_cme,
        "etfWeekendGap": etf_gap,
        "unlocks": unlocks,
        "protocols": protocols,
        "supplyOverhangCompact": supply_compact,
        "eventBlackout": event_blackout,
        "upcomingEvents": upcoming_events,
    }

    out_path = out_dir / "tokenomics-macro.json"
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    out_path.write_text(serialized, encoding="utf-8")
    size_kb = len(serialized.encode("utf-8")) / 1024.0
    nl = tradfi_macro.get("netLiquidity") or {}
    print(
        f"[tokenomics-macro-v2] wrote {out_path} ({size_kb:.1f} KB) "
        f"| q={quality} | tradfi={avail_assets}/9 score={tradfi_macro['score']} ({tradfi_macro['regime']}) "
        f"| netLiq={'OK ' + str(nl.get('netLiqB')) + 'B d4w=' + str(nl.get('delta4wB')) if nl.get('available') else 'N/A'} "
        f"| etfGap={etf_gap['status']} ({etf_gap['gapPct']:+.2f}%) "
        f"| unlocks={len(unlocks)} | protocols={len(protocols)} | compact={len(supply_compact)} "
        f"| histDays={history_window_days} | blackout={event_blackout['status']}"
    )


if __name__ == "__main__":
    main()
