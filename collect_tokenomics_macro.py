#!/usr/bin/env python3
"""
GOAT Crypto Hub — TAB-04 Tokenomics & Macro Collector ($0/month)
Pure Python 3.11+ standard library implementation for GitHub Actions (zero extra pip deps).
Collects:
  1. TradFi Macro (DXY, US10Y, NDX, SPX, VIX, Gold) + BTC/Gold ratio + Risk-On/Off Score (0-100)
  2. CME Bitcoin Futures Weekend Gap Tracker (Friday 21:00 UTC reference via Binance Vision / OKX)
  3. Cliff Unlock Supply Shock Radar (DefiLlama emissions attempt -> live-priced CEX schedule)
  4. Protocol Revenue, Fees, TVL, P/F & Spot Quality Score (DefiLlama + CoinLore + Binance/OKX)
  5. Tier-1 Macro Event Blackout Calendar (FOMC, CPI, NFP, PCE, Monthly Options Expiry)
Outputs compact tokenomics-macro.json (< 120 KB).
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

TRADFI_SPECS: list[dict[str, str]] = [
    {"id": "DXY", "label": "US Dollar Index", "symbol": "DX-Y.NYB", "fred": "DTWEXBGS", "unit": "index"},
    {"id": "US10Y", "label": "US 10Y Yield", "symbol": "^TNX", "fred": "DGS10", "unit": "pct"},
    {"id": "NDX", "label": "Nasdaq Composite", "symbol": "^IXIC", "fred": "NASDAQCOM", "unit": "index"},
    {"id": "SPX", "label": "S&P 500", "symbol": "^GSPC", "fred": "SP500", "unit": "index"},
    {"id": "VIX", "label": "CBOE VIX", "symbol": "^VIX", "fred": "VIXCLS", "unit": "index"},
    {"id": "GOLD", "label": "Gold (XAU/USD)", "symbol": "GC=F", "fred": "", "unit": "usd"},
]

# Verified DefiLlama mappings (parentProtocol / chain slugs) for top CEX tokens
PROTOCOL_MAP: list[dict[str, Any]] = [
    {"symbol": "HYPE", "name": "Hyperliquid", "category": "Perps L1", "parent": "parent#hyperliquid", "slugs": ["hyperliquid-perps", "hyperliquid-spot-orderbook"], "chain": "Hyperliquid L1"},
    {"symbol": "AAVE", "name": "Aave", "category": "Lending", "parent": "parent#aave", "slugs": ["aave-v3", "aave-v4", "aave-v2"], "chain": None},
    {"symbol": "SOL", "name": "Solana", "category": "Layer 1", "parent": None, "slugs": ["solana"], "chain": "Solana"},
    {"symbol": "ETH", "name": "Ethereum", "category": "Layer 1", "parent": None, "slugs": ["ethereum"], "chain": "Ethereum"},
    {"symbol": "TRX", "name": "Tron", "category": "Layer 1", "parent": None, "slugs": ["tron"], "chain": "Tron"},
    {"symbol": "BNB", "name": "BNB Chain", "category": "Layer 1", "parent": None, "slugs": ["bsc"], "chain": "BSC"},
    {"symbol": "SUI", "name": "Sui", "category": "Layer 1", "parent": None, "slugs": ["sui", "sui-foundation"], "chain": "Sui"},
    {"symbol": "AVAX", "name": "Avalanche", "category": "Layer 1", "parent": None, "slugs": ["avalanche"], "chain": "Avalanche"},
    {"symbol": "ARB", "name": "Arbitrum", "category": "Layer 2", "parent": None, "slugs": ["arbitrum"], "chain": "Arbitrum"},
    {"symbol": "OP", "name": "Optimism", "category": "Layer 2", "parent": "parent#optimism-foundation", "slugs": ["optimism", "superchain"], "chain": "Optimism"},
    {"symbol": "UNI", "name": "Uniswap", "category": "DEX", "parent": "parent#uniswap", "slugs": ["uniswap-v3", "uniswap-v4", "uniswap-v2"], "chain": None},
    {"symbol": "RAY", "name": "Raydium", "category": "DEX", "parent": "parent#raydium", "slugs": ["raydium-amm", "launchlab"], "chain": None},
    {"symbol": "JUP", "name": "Jupiter", "category": "DEX / Perps", "parent": "parent#jupiter", "slugs": ["jupiter-perpetual-exchange", "jupiter-lend", "jupiter-1000x"], "chain": None},
    {"symbol": "CAKE", "name": "PancakeSwap", "category": "DEX", "parent": "parent#pancakeswap", "slugs": ["pancakeswap-amm", "pancakeswap-amm-v3", "pancakeswap-infinity"], "chain": None},
    {"symbol": "AERO", "name": "Aerodrome", "category": "DEX", "parent": "parent#aero-protocol", "slugs": ["aerodrome-slipstream", "aerodrome-v1"], "chain": None},
    {"symbol": "SKY", "name": "Sky (Maker)", "category": "CDP / RWA", "parent": "parent#maker", "slugs": ["sky-lending", "sky-money"], "chain": None},
    {"symbol": "ENA", "name": "Ethena", "category": "Synthetic USD", "parent": "parent#ethena", "slugs": ["ethena-usde"], "chain": None},
    {"symbol": "LDO", "name": "Lido", "category": "Liquid Staking", "parent": "parent#lido", "slugs": ["lido-liquid-staking"], "chain": None},
    {"symbol": "PENDLE", "name": "Pendle", "category": "Yield", "parent": "parent#pendle", "slugs": ["pendle-v2", "boros"], "chain": None},
    {"symbol": "GMX", "name": "GMX", "category": "Perps", "parent": "parent#gmx", "slugs": ["gmx-solana", "gmx-evm"], "chain": None},
    {"symbol": "CRV", "name": "Curve", "category": "DEX", "parent": "parent#curve-finance", "slugs": ["curve-dex", "crvusd"], "chain": None},
    {"symbol": "MORPHO", "name": "Morpho", "category": "Lending", "parent": "parent#morpho", "slugs": ["morpho-blue", "morpho-midnight"], "chain": None},
    {"symbol": "LINK", "name": "Chainlink", "category": "Oracle", "parent": "parent#chainlink", "slugs": ["chainlink-staking", "chainlink-requests"], "chain": None},
]

# Structured live-priced CEX Cliff Unlock Schedule (~18 active vesting tokens)
# Used gracefully whenever api.llama.fi/emissions is gated (402) or unreachable.
UNLOCK_SCHEDULE: list[dict[str, Any]] = [
    {"symbol": "SUI", "name": "Sui", "day": 1, "hour": 0, "tokens": 58_000_000, "category": "Investor / Series A-B", "fallback_mcap": 9_500_000_000},
    {"symbol": "ENA", "name": "Ethena", "day": 2, "hour": 8, "tokens": 171_000_000, "category": "Ecosystem / Team", "fallback_mcap": 2_800_000_000},
    {"symbol": "IMX", "name": "Immutable", "day": 4, "hour": 0, "tokens": 24_500_000, "category": "Ecosystem Dev", "fallback_mcap": 1_800_000_000},
    {"symbol": "ALT", "name": "AltLayer", "day": 25, "hour": 10, "tokens": 240_000_000, "category": "Investors / Advisors", "fallback_mcap": 320_000_000},
    {"symbol": "APT", "name": "Aptos", "day": 12, "hour": 8, "tokens": 11_310_000, "category": "Core Contributors", "fallback_mcap": 4_200_000_000},
    {"symbol": "STRK", "name": "Starknet", "day": 15, "hour": 0, "tokens": 127_000_000, "category": "Early Investors / Team", "fallback_mcap": 1_100_000_000},
    {"symbol": "SEI", "name": "Sei", "day": 15, "hour": 8, "tokens": 55_500_000, "category": "Team / Foundation", "fallback_mcap": 1_700_000_000},
    {"symbol": "ARB", "name": "Arbitrum", "day": 16, "hour": 13, "tokens": 92_650_000, "category": "Team & Investors", "fallback_mcap": 2_600_000_000},
    {"symbol": "ZK", "name": "ZKsync", "day": 17, "hour": 8, "tokens": 173_000_000, "category": "Investors / Team", "fallback_mcap": 580_000_000},
    {"symbol": "ONDO", "name": "Ondo Finance", "day": 18, "hour": 0, "tokens": 85_000_000, "category": "Ecosystem Growth", "fallback_mcap": 3_400_000_000},
    {"symbol": "ZRO", "name": "LayerZero", "day": 20, "hour": 12, "tokens": 25_700_000, "category": "Strategic Partners", "fallback_mcap": 850_000_000},
    {"symbol": "PYTH", "name": "Pyth Network", "day": 20, "hour": 14, "tokens": 90_000_000, "category": "Publisher Rewards", "fallback_mcap": 1_100_000_000},
    {"symbol": "WLD", "name": "Worldcoin", "day": 24, "hour": 0, "tokens": 37_200_000, "category": "Community / TFH", "fallback_mcap": 2_100_000_000},
    {"symbol": "JUP", "name": "Jupiter", "day": 28, "hour": 14, "tokens": 53_400_000, "category": "Team / Jupuary", "fallback_mcap": 1_800_000_000},
    {"symbol": "HYPE", "name": "Hyperliquid", "day": 29, "hour": 0, "tokens": 9_920_000, "category": "Core Contributors", "fallback_mcap": 11_000_000_000},
    {"symbol": "OP", "name": "Optimism", "day": 30, "hour": 0, "tokens": 31_340_000, "category": "Core Contributors / Investors", "fallback_mcap": 1_900_000_000},
    {"symbol": "TIA", "name": "Celestia", "day": 31, "hour": 12, "tokens": 18_500_000, "category": "Early Backers", "fallback_mcap": 1_700_000_000},
    {"symbol": "EIGEN", "name": "EigenLayer", "day": 1, "hour": 16, "tokens": 36_800_000, "category": "Investors / Contributors", "fallback_mcap": 750_000_000},
]

# Explicit 2026–2027 Tier-1 macro event schedule (UTC) + monthly rule-based fallback for any future year
EXPLICIT_MACRO_EVENTS: list[tuple[str, str, str, str, str, str]] = [
    ("fomc-2026-12", "FOMC", "Fed FOMC Rate Decision & Powell Press", "Họp lãi suất Fed (FOMC) & họp báo Powell", "2026-12-09T19:00:00Z", "HIGH"),
    ("cpi-2026-12", "CPI", "US CPI Inflation Report", "Công bố lạm phát CPI Mỹ", "2026-12-10T13:30:00Z", "HIGH"),
    ("pce-2026-12", "PCE", "US Core PCE Price Index", "Chỉ số lạm phát lõi PCE Mỹ", "2026-12-23T13:30:00Z", "HIGH"),
    ("nfp-2027-01", "NFP", "US Non-Farm Payrolls (NFP)", "Bảng lương Phi Nông Nghiệp Mỹ (NFP)", "2027-01-08T13:30:00Z", "HIGH"),
    ("cpi-2027-01", "CPI", "US CPI Inflation Report", "Công bố lạm phát CPI Mỹ", "2027-01-13T13:30:00Z", "HIGH"),
    ("fomc-2027-01", "FOMC", "Fed FOMC Rate Decision & Powell Press", "Họp lãi suất Fed (FOMC) & họp báo Powell", "2027-01-27T19:00:00Z", "HIGH"),
    ("pce-2027-01", "PCE", "US Core PCE Price Index", "Chỉ số lạm phát lõi PCE Mỹ", "2027-01-29T13:30:00Z", "HIGH"),
    ("nfp-2027-02", "NFP", "US Non-Farm Payrolls (NFP)", "Bảng lương Phi Nông Nghiệp Mỹ (NFP)", "2027-02-05T13:30:00Z", "HIGH"),
    ("cpi-2027-02", "CPI", "US CPI Inflation Report", "Công bố lạm phát CPI Mỹ", "2027-02-10T13:30:00Z", "HIGH"),
    ("pce-2027-02", "PCE", "US Core PCE Price Index", "Chỉ số lạm phát lõi PCE Mỹ", "2027-02-26T13:30:00Z", "HIGH"),
    ("nfp-2027-03", "NFP", "US Non-Farm Payrolls (NFP)", "Bảng lương Phi Nông Nghiệp Mỹ (NFP)", "2027-03-05T13:30:00Z", "HIGH"),
    ("cpi-2027-03", "CPI", "US CPI Inflation Report", "Công bố lạm phát CPI Mỹ", "2027-03-10T12:30:00Z", "HIGH"),
    ("fomc-2027-03", "FOMC", "Fed FOMC Rate Decision & Dot Plot", "Họp lãi suất Fed (FOMC) & biểu đồ Dot Plot", "2027-03-17T18:00:00Z", "HIGH"),
    ("pce-2027-03", "PCE", "US Core PCE Price Index", "Chỉ số lạm phát lõi PCE Mỹ", "2027-03-26T12:30:00Z", "HIGH"),
]

EVENT_NOTES: dict[str, tuple[str, str]] = {
    "FOMC": (
        "Rate path & Powell tone drive multi-week crypto liquidity trends. Avoid fresh futures entries during blackout.",
        "Lộ trình lãi suất & phát biểu Powell quyết định thanh khoản nhiều tuần. Không mở lệnh Futures mới trong cửa sổ cấm.",
    ),
    "CPI": (
        "Inflation print routinely whipsaws BTC 2–5% both ways within 15 minutes.",
        "Dữ liệu lạm phát thường quét BTC 2–5% cả 2 đầu chỉ trong 15 phút đầu.",
    ),
    "NFP": (
        "US labor report hits DXY, yields, and leveraged crypto positions simultaneously.",
        "Báo cáo việc làm Mỹ tác động mạnh đồng thời lên DXY, lợi suất và đòn bẩy Crypto.",
    ),
    "PCE": (
        "Fed's preferred inflation gauge — high sensitivity for risk assets and yields.",
        "Thước đo lạm phát ưa thích của Fed — nhạy cảm trực tiếp với tài sản rủi ro và lợi suất.",
    ),
    "OPTIONS_EXPIRY": (
        "Monthly BTC & ETH options settle at 08:00 UTC — watch Max Pain magnets.",
        "Đáo hạn quyền chọn BTC & ETH hàng tháng lúc 08:00 UTC — chú ý vùng hút giá Max Pain.",
    ),
}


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
                    "Accept": "application/json,text/csv,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    continue
                return resp.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            if attempt < retries:
                time.sleep(0.45 * (attempt + 1))
    return None


def fetch_json(url: str, timeout: int = 8, retries: int = 1) -> Any:
    raw = fetch_text(url, timeout=timeout, retries=retries)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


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


def fetch_yahoo_series(symbol: str, host_idx: int = 0) -> tuple[list[float], str] | tuple[None, str]:
    hosts = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
    encoded = urllib.parse.quote(symbol, safe="")
    for offset in range(2):
        host = hosts[(host_idx + offset) % 2]
        url = f"https://{host}/v8/finance/chart/{encoded}?range=3mo&interval=1d"
        data = fetch_json(url, timeout=7, retries=0)
        try:
            res = data["chart"]["result"][0]
            raw_closes = res["indicators"]["quote"][0].get("close", [])
            closes = [float(c) for c in raw_closes if c is not None and float(c) > 0]
            reg_px = res.get("meta", {}).get("regularMarketPrice")
            if reg_px is not None and float(reg_px) > 0 and closes:
                closes[-1] = float(reg_px)
            elif reg_px is not None and float(reg_px) > 0:
                closes = [float(reg_px)]
            if len(closes) >= 2:
                return closes, f"yahoo:{host.split('.')[0]}"
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.35)
    return None, "unavailable"


def fetch_fred_series(series_id: str) -> tuple[list[float], str] | tuple[None, str]:
    if not series_id:
        return None, "unavailable"
    cosd = (datetime.now(timezone.utc) - timedelta(days=95)).strftime("%Y-%m-%d")
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={cosd}"
    raw = fetch_text(url, timeout=4, retries=0)
    if not raw or "<html" in raw.lower():
        return None, "unavailable"
    closes: list[float] = []
    for line in raw.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        val_str = parts[1].strip()
        if not val_str or val_str == ".":
            continue
        try:
            v = float(val_str)
            if v > 0:
                closes.append(v)
        except ValueError:
            continue
    if len(closes) >= 2:
        return closes, f"fred:{series_id}"
    return None, "unavailable"


def fetch_spot_klines_1d(symbol: str, limit: int = 40) -> list[tuple[int, float]]:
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


def pct_change(closes: list[float], lookback: int) -> float:
    if len(closes) < 2:
        return 0.0
    idx = max(0, len(closes) - 1 - lookback)
    base = closes[idx]
    if base <= 0:
        return 0.0
    return (closes[-1] - base) / base * 100.0


def classify_crypto_impact(asset_id: str, chg_1d: float, chg_7d: float, above_ema20: bool) -> str:
    if asset_id == "VIX":
        if chg_1d >= 6.0 or chg_7d >= 12.0:
            return "BEARISH"
        if chg_1d <= -5.0 or chg_7d <= -10.0:
            return "BULLISH"
        return "NEUTRAL"
    if asset_id in ("DXY", "US10Y"):
        if chg_7d >= 0.9 or chg_1d >= 0.55:
            return "BEARISH"
        if chg_7d <= -0.6 or chg_1d <= -0.35:
            return "BULLISH"
        return "NEUTRAL"
    if asset_id in ("NDX", "SPX"):
        if above_ema20 and chg_7d >= 0.3:
            return "BULLISH"
        if not above_ema20 and chg_7d <= -0.8:
            return "BEARISH"
        return "NEUTRAL"
    # GOLD: neutral to mildly supportive unless spiking hard during panic
    if chg_7d >= 2.0:
        return "BULLISH"
    if chg_7d <= -2.5:
        return "BEARISH"
    return "NEUTRAL"


def collect_tradfi_macro(now_ms: int) -> dict[str, Any]:
    assets: list[dict[str, Any]] = []
    gold_closes: list[float] = []

    for idx, spec in enumerate(TRADFI_SPECS):
        aid = spec["id"]
        closes, src = fetch_yahoo_series(spec["symbol"], host_idx=idx)
        time.sleep(0.35)

        if closes is None and aid == "GOLD":
            paxg = fetch_spot_klines_1d("PAXG", limit=45)
            if len(paxg) >= 5:
                closes = [c for _, c in paxg]
                src = "binance-paxg"

        if closes is None and spec["fred"]:
            closes, src = fetch_fred_series(spec["fred"])

        if closes and aid == "US10Y":
            closes = [c / 10.0 if c > 20.0 else c for c in closes]

        if closes and len(closes) >= 2:
            if aid == "GOLD":
                gold_closes = closes
            price = closes[-1]
            ema20 = compute_ema(closes, 20)
            above_ema20 = price >= ema20
            c1d = pct_change(closes, 1)
            c7d = pct_change(closes, 5)
            c30d = pct_change(closes, 21)
            assets.append({
                "id": aid,
                "label": spec["label"],
                "symbol": spec["symbol"],
                "price": round_num(price, 3 if aid == "US10Y" else 2),
                "change1dPct": round_num(c1d, 2),
                "change7dPct": round_num(c7d, 2),
                "change30dPct": round_num(c30d, 2),
                "ema20": round_num(ema20, 3 if aid == "US10Y" else 2),
                "aboveEma20": above_ema20,
                "cryptoImpact": classify_crypto_impact(aid, c1d, c7d, above_ema20),
                "unit": spec["unit"],
                "source": src,
                "updatedAt": now_ms,
                "available": True,
            })
        else:
            assets.append({
                "id": aid,
                "label": spec["label"],
                "symbol": spec["symbol"],
                "price": 0.0,
                "change1dPct": 0.0,
                "change7dPct": 0.0,
                "change30dPct": 0.0,
                "ema20": 0.0,
                "aboveEma20": False,
                "cryptoImpact": "NEUTRAL",
                "unit": spec["unit"],
                "source": "unavailable",
                "updatedAt": now_ms,
                "available": False,
            })

    # BTC / Gold ratio
    btc_1d = fetch_spot_klines_1d("BTC", limit=40)
    btc_gold: dict[str, Any] | None = None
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

    return compute_tradfi_macro_score(assets, btc_gold)


def compute_tradfi_macro_score(
    assets: list[dict[str, Any]],
    btc_gold: dict[str, Any] | None,
) -> dict[str, Any]:
    by_id = {a["id"]: a for a in assets if a.get("available")}
    drivers: list[str] = []
    drivers_vi: list[str] = []

    # 1) VIX pillar (0..30)
    vix = by_id.get("VIX")
    if vix:
        vp = float(vix["price"])
        if vp < 14:
            p_vix = 30
        elif vp < 18:
            p_vix = 25
        elif vp < 22:
            p_vix = 16
        elif vp < 24:
            p_vix = 10
        elif vp < 30:
            p_vix = 4
        else:
            p_vix = 0
        if vp < 18:
            drivers.append(f"VIX calm at {vp:.1f}")
            drivers_vi.append(f"VIX êm ái ({vp:.1f})")
        elif vp >= 24:
            drivers.append(f"VIX fear spike at {vp:.1f}")
            drivers_vi.append(f"VIX báo động ({vp:.1f})")
    else:
        p_vix = 15

    # 2) DXY pillar (0..25)
    dxy = by_id.get("DXY")
    if dxy:
        d7 = float(dxy["change7dPct"])
        p_dxy = 13
        if d7 <= -1.0:
            p_dxy = 25
            drivers.append(f"DXY weakening ({d7:+.2f}% 7D)")
            drivers_vi.append(f"DXY suy yếu ({d7:+.2f}% 7D)")
        elif d7 <= -0.25:
            p_dxy = 20
        elif d7 <= 0.4:
            p_dxy = 15
        elif d7 <= 1.0:
            p_dxy = 9
        else:
            p_dxy = 3
            drivers.append(f"DXY surging ({d7:+.2f}% 7D)")
            drivers_vi.append(f"DXY tăng giật ({d7:+.2f}% 7D)")
        if not dxy["aboveEma20"]:
            p_dxy = min(25, p_dxy + 3)
    else:
        p_dxy = 12

    # 3) Equities pillar: NDX + SPX (0..25)
    ndx = by_id.get("NDX")
    spx = by_id.get("SPX")
    eq_ref = ndx or spx
    if eq_ref:
        eq7 = float(eq_ref["change7dPct"])
        p_eq = 12
        if eq_ref["aboveEma20"]:
            p_eq = 20 if eq7 >= 0 else 16
            if eq7 >= 1.5:
                p_eq = 25
                drivers.append(f"{eq_ref['id']} above EMA20 ({eq7:+.2f}% 7D)")
                drivers_vi.append(f"{eq_ref['id']} giữ trên EMA20 ({eq7:+.2f}% 7D)")
        else:
            p_eq = 7 if eq7 > -2.5 else 2
            drivers.append(f"{eq_ref['id']} below EMA20 ({eq7:+.2f}% 7D)")
            drivers_vi.append(f"{eq_ref['id']} gãy dưới EMA20 ({eq7:+.2f}% 7D)")
    else:
        p_eq = 12

    # 4) US10Y Yields pillar (0..20)
    y10 = by_id.get("US10Y")
    if y10:
        y7 = float(y10["change7dPct"])
        yp = float(y10["price"])
        if y7 <= -2.0:
            p_yld = 20
        elif y7 <= 0.8:
            p_yld = 16
        elif y7 <= 2.5:
            p_yld = 10
        else:
            p_yld = 3
            drivers.append(f"US10Y jumping ({yp:.2f}%, {y7:+.1f}% 7D)")
            drivers_vi.append(f"Lợi suất US10Y giật ({yp:.2f}%, {y7:+.1f}% 7D)")
    else:
        p_yld = 10

    score = int(round(clamp(p_vix + p_dxy + p_eq + p_yld, 0, 100)))

    # Hard Risk-Off guardrails per TAB-04 spec
    if vix and float(vix["price"]) >= 24.0:
        score = min(score, 38)
    if (
        dxy
        and y10
        and ndx
        and float(dxy["change7dPct"]) >= 1.2
        and float(y10["change7dPct"]) >= 3.0
        and not ndx["aboveEma20"]
    ):
        score = min(score, 35)

    if score >= 65:
        regime = "RISK_ON"
    elif score >= 40:
        regime = "CAUTION"
    else:
        regime = "RISK_OFF"

    if not drivers:
        drivers = ["Mixed TradFi signals — watching DXY & US10Y direction"]
        drivers_vi = ["Tín hiệu TradFi giằng co — theo dõi hướng DXY & US10Y"]

    return {
        "score": score,
        "regime": regime,
        "defensiveMode": regime == "RISK_OFF",
        "pillars": {
            "vix": int(p_vix),
            "dxy": int(p_dxy),
            "equities": int(p_eq),
            "yields": int(p_yld),
        },
        "assets": assets,
        "btcGold": btc_gold,
        "drivers": drivers[:4],
        "driversVi": drivers_vi[:4],
    }


def compute_cme_weekend_gap(bars: list[dict[str, float]], now_ms: int, ref_source: str) -> dict[str, Any]:
    if not bars:
        return {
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

    # Locate the most recent completed Friday 20:00-21:00 UTC bar (closes at 21:00 UTC Friday)
    fri_bar: dict[str, float] | None = None
    fri_close_ts = 0
    for bar in reversed(bars):
        open_dt = datetime.fromtimestamp(bar["ts"] / 1000.0, tz=timezone.utc)
        if open_dt.weekday() == 4 and open_dt.hour == 20:
            close_ts = int(bar["ts"] + 3_600_000)
            if close_ts <= now_ms:
                fri_bar = bar
                fri_close_ts = close_ts
                break

    # Fallback: most recent Friday bar <= 20:00 UTC
    if fri_bar is None:
        for bar in reversed(bars):
            open_dt = datetime.fromtimestamp(bar["ts"] / 1000.0, tz=timezone.utc)
            if open_dt.weekday() == 4 and open_dt.hour <= 20:
                fri_bar = bar
                fri_close_ts = int(bar["ts"] + 3_600_000)
                break

    btc_now = float(bars[-1]["close"])
    if fri_bar is None or fri_bar["close"] <= 0:
        return {
            "cmeFridayClose": round_num(btc_now, 2),
            "cmeCloseTimestampMs": now_ms,
            "btcNow": round_num(btc_now, 2),
            "gapUsd": 0.0,
            "gapPct": 0.0,
            "direction": "FLAT",
            "status": "NO_GAP",
            "inSweetSpot": False,
            "isWeekendSession": False,
            "filled": False,
            "filledAtMs": None,
            "fillTargetPrice": round_num(btc_now, 2),
            "referenceSource": ref_source,
        }

    cme_close = float(fri_bar["close"])
    sunday_reopen_ts = fri_close_ts + 49 * 3_600_000  # Fri 21:00 UTC -> Sun 22:00 UTC
    is_weekend = now_ms < sunday_reopen_ts

    filled = False
    filled_at_ms: int | None = None
    if not is_weekend:
        for bar in bars:
            if bar["ts"] < sunday_reopen_ts:
                continue
            if bar["low"] <= cme_close <= bar["high"]:
                filled = True
                filled_at_ms = int(bar["ts"])
                break

    gap_usd = btc_now - cme_close
    gap_pct = (gap_usd / cme_close) * 100.0
    abs_gap = abs(gap_pct)
    direction = "UP" if gap_pct > 0.05 else "DOWN" if gap_pct < -0.05 else "FLAT"
    in_sweet = 1.0 <= abs_gap <= 3.5

    if filled:
        status = "FILLED"
    elif abs_gap < 0.6:
        status = "NO_GAP"
    elif abs_gap > 4.5:
        status = "BREAKAWAY_RISK"
    else:
        status = "FILLABLE_GAP"

    return {
        "cmeFridayClose": round_num(cme_close, 2),
        "cmeCloseTimestampMs": fri_close_ts,
        "btcNow": round_num(btc_now, 2),
        "gapUsd": round_num(gap_usd, 2),
        "gapPct": round_num(gap_pct, 2),
        "direction": direction,
        "status": status,
        "inSweetSpot": bool(in_sweet and not filled),
        "isWeekendSession": is_weekend,
        "filled": filled,
        "filledAtMs": filled_at_ms,
        "fillTargetPrice": round_num(cme_close, 2),
        "referenceSource": ref_source,
    }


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

    # Supplement missing venues (e.g. HYPE, SKY) from OKX spot tickers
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


def fetch_coinlore_mcaps() -> dict[str, dict[str, float]]:
    mcaps: dict[str, dict[str, float]] = {}
    for start in (0, 100, 200):
        data = fetch_json(f"https://api.coinlore.net/api/tickers/?start={start}&limit=100", timeout=8, retries=0)
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            continue
        for r in rows:
            sym = str(r.get("symbol") or "").upper()
            if not sym:
                continue
            try:
                mc = float(r.get("market_cap_usd") or 0.0)
                px = float(r.get("price_usd") or 0.0)
                vol = float(r.get("volume24") or 0.0)
                chg = float(r.get("percent_change_24h") or 0.0)
            except (ValueError, TypeError):
                continue
            if mc > 0 and (sym not in mcaps or mc > mcaps[sym]["mcap"]):
                mcaps[sym] = {"mcap": mc, "price": px, "vol24h": vol, "change24h": chg}
        time.sleep(0.15)
    return mcaps


def classify_unlock_shock(days_to_unlock: float, pct_circ: float, to_daily_vol: float) -> tuple[str, str, str, str]:
    if -3.0 <= days_to_unlock <= 0.0:
        return (
            "POST_UNLOCK_SQUEEZE_WATCH",
            "POST_UNLOCK_SQUEEZE",
            "Unlocked within T+0..T+3d — watch post-unlock short squeeze exhaustion.",
            "Đã mở khóa trong T+0..T+3 ngày — canh nhịp ép Short ngược sau khi hấp thụ cung.",
        )
    if days_to_unlock <= 14.0 and (pct_circ >= 5.0 or to_daily_vol >= 2.0):
        return (
            "EXTREME_SHOCK",
            "AVOID_SPOT_PAIR_SHORT",
            "Extreme supply shock within 14d — avoid Spot, consider pair short hedge.",
            "Sốc cung cực đoan trong 14 ngày — tránh mua Spot, cân nhắc Pair Short phòng vệ.",
        )
    if days_to_unlock <= 30.0 and (pct_circ >= 2.5 or to_daily_vol >= 1.0):
        return (
            "HIGH_SHOCK",
            "REDUCE_SPOT_HEDGE",
            "High cliff unlock overhang — tighten Spot risk or hedge into event.",
            "Áp lực mở khóa cao — giảm tỷ trọng Spot hoặc phòng vệ trước giờ ra cung.",
        )
    if pct_circ >= 1.2 or to_daily_vol >= 0.45:
        return (
            "MODERATE_WATCH",
            "MONITOR_ABSORPTION",
            "Moderate scheduled supply — track spot volume absorption.",
            "Cung mở khóa vừa phải — theo dõi lực hấp thụ của thanh khoản Spot.",
        )
    return (
        "LOW_IMPACT",
        "NEUTRAL_NOISE",
        "Small relative to float & daily turnover.",
        "Quy mô nhỏ so với cung lưu hành và thanh khoản ngày.",
    )


def _nearest_monthly_unlock_dt(day_of_month: int, hour_utc: int, now_dt: datetime) -> datetime:
    def _build(year: int, month: int) -> datetime:
        last_day = calendar.monthrange(year, month)[1]
        return datetime(year, month, min(day_of_month, last_day), hour_utc, 0, 0, tzinfo=timezone.utc)

    candidates = []
    for delta in (-1, 0, 1):
        m = now_dt.month + delta
        y = now_dt.year
        if m < 1:
            m += 12
            y -= 1
        elif m > 12:
            m -= 12
            y += 1
        candidates.append(_build(y, m))

    # Pick candidate inside [-3d, +30d], preferring the one closest to now
    valid = [c for c in candidates if -3.0 <= (c - now_dt).total_seconds() / 86400.0 <= 30.0]
    if valid:
        valid.sort(key=lambda c: (0 if c >= now_dt - timedelta(days=3) else 1, abs((c - now_dt).total_seconds())))
        return valid[0]
    future = [c for c in candidates if c >= now_dt]
    return future[0] if future else candidates[-1]


def collect_cliff_unlocks(
    tickers: dict[str, dict[str, float]],
    mcaps: dict[str, dict[str, float]],
    now_ms: int,
) -> list[dict[str, Any]]:
    # Graceful attempt at DefiLlama emissions (currently returns 402 Payment Required)
    llama_emissions = fetch_json("https://api.llama.fi/emissions", timeout=5, retries=0)
    items: list[dict[str, Any]] = []
    now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)

    if isinstance(llama_emissions, list) and len(llama_emissions) > 5:
        for proto in llama_emissions:
            sym = str(proto.get("token") or proto.get("symbol") or "").upper()
            if ":" in sym:
                sym = sym.split(":")[-1].strip()
            if not sym or sym not in tickers:
                continue
            events = proto.get("events") or proto.get("unlocks") or []
            if not isinstance(events, list):
                continue
            for ev in events:
                ts = ev.get("timestamp")
                if not ts:
                    continue
                ev_ms = int(float(ts) * 1000 if float(ts) < 1e12 else float(ts))
                days = (ev_ms - now_ms) / 86_400_000.0
                if days < -3.0 or days > 30.0:
                    continue
                tokens_arr = ev.get("noOfTokens") or []
                unlock_tokens = sum(float(x) for x in tokens_arr) if isinstance(tokens_arr, list) else float(ev.get("amount") or 0)
                if unlock_tokens <= 0:
                    continue
                px = tickers[sym]["price"]
                vol = max(tickers[sym]["volume24h"], mcaps.get(sym, {}).get("vol24h", 0.0), 1.0)
                mcap = max(mcaps.get(sym, {}).get("mcap", 0.0), px * unlock_tokens * 5.0, 1.0)
                unlock_usd = unlock_tokens * px
                pct_circ = (unlock_usd / mcap) * 100.0
                to_vol = unlock_usd / max(vol, 1.0)
                shock, phase, note, note_vi = classify_unlock_shock(days, pct_circ, to_vol)
                items.append({
                    "id": f"dl-{sym}-{ev_ms}",
                    "symbol": sym,
                    "name": str(proto.get("name") or sym),
                    "unlockAtMs": ev_ms,
                    "unlockDateIso": datetime.fromtimestamp(ev_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                    "daysToUnlock": round_num(days, 1),
                    "unlockTokens": round_num(unlock_tokens, 0),
                    "unlockUsd": round_num(unlock_usd, 0),
                    "priceUsd": round_price(px),
                    "circMarketCapUsd": round_num(mcap, 0),
                    "dailySpotVolUsd": round_num(vol, 0),
                    "unlockPctCirc": round_num(pct_circ, 2),
                    "unlockToDailyVol": round_num(to_vol, 2),
                    "shockLevel": shock,
                    "actionPhase": phase,
                    "category": str(ev.get("category") or "Cliff Unlock"),
                    "note": note,
                    "noteVi": note_vi,
                    "source": "defillama",
                })

    if not items:
        for row in UNLOCK_SCHEDULE:
            sym = row["symbol"]
            dt = _nearest_monthly_unlock_dt(row["day"], row["hour"], now_dt)
            ev_ms = int(dt.timestamp() * 1000)
            days = (ev_ms - now_ms) / 86_400_000.0
            if days < -3.0 or days > 30.0:
                continue
            tk = tickers.get(sym, {})
            mc = mcaps.get(sym, {})
            px = float(tk.get("price") or mc.get("price") or 0.0)
            if px <= 0:
                continue
            vol = max(float(tk.get("volume24h") or 0.0), float(mc.get("vol24h") or 0.0), 1.0)
            mcap = max(float(mc.get("mcap") or row["fallback_mcap"]), px * row["tokens"] * 4.0, 1.0)
            unlock_tokens = float(row["tokens"])
            unlock_usd = unlock_tokens * px
            pct_circ = (unlock_usd / mcap) * 100.0
            to_vol = unlock_usd / max(vol, 1.0)
            shock, phase, note, note_vi = classify_unlock_shock(days, pct_circ, to_vol)
            items.append({
                "id": f"sched-{sym}-{dt.strftime('%Y%m%d')}",
                "symbol": sym,
                "name": row["name"],
                "unlockAtMs": ev_ms,
                "unlockDateIso": dt.isoformat().replace("+00:00", "Z"),
                "daysToUnlock": round_num(days, 1),
                "unlockTokens": round_num(unlock_tokens, 0),
                "unlockUsd": round_num(unlock_usd, 0),
                "priceUsd": round_price(px),
                "circMarketCapUsd": round_num(mcap, 0),
                "dailySpotVolUsd": round_num(vol, 0),
                "unlockPctCirc": round_num(pct_circ, 2),
                "unlockToDailyVol": round_num(to_vol, 2),
                "shockLevel": shock,
                "actionPhase": phase,
                "category": row["category"],
                "note": note,
                "noteVi": note_vi,
                "source": "scheduled_live_priced",
            })

    rank = {
        "EXTREME_SHOCK": 0,
        "POST_UNLOCK_SQUEEZE_WATCH": 1,
        "HIGH_SHOCK": 2,
        "MODERATE_WATCH": 3,
        "LOW_IMPACT": 4,
    }
    items.sort(key=lambda x: (rank.get(x["shockLevel"], 9), abs(x["daysToUnlock"])))
    return items[:20]


def compute_spot_quality(
    fees_30d: float,
    revenue_30d: float,
    fees_chg_30d: float | None,
    tvl_usd: float,
    mcap_usd: float,
) -> tuple[float | None, float | None, float | None, int, str]:
    ann_pf = (mcap_usd / (fees_30d * 12.0)) if (mcap_usd > 0 and fees_30d > 10_000) else None
    ann_pr = (mcap_usd / (revenue_30d * 12.0)) if (mcap_usd > 0 and revenue_30d > 10_000) else None
    capture = (revenue_30d / fees_30d * 100.0) if (fees_30d > 0 and revenue_30d >= 0) else None
    if capture is not None:
        capture = clamp(capture, 0.0, 100.0)

    score = 0.0
    # 1) Fees magnitude (0..25)
    if fees_30d >= 50_000_000:
        score += 25
    elif fees_30d >= 15_000_000:
        score += 20
    elif fees_30d >= 5_000_000:
        score += 15
    elif fees_30d >= 1_000_000:
        score += 10
    elif fees_30d >= 200_000:
        score += 5

    # 2) Valuation P/F (0..25)
    if ann_pf is not None:
        if ann_pf <= 15:
            score += 25
        elif ann_pf <= 30:
            score += 20
        elif ann_pf <= 60:
            score += 14
        elif ann_pf <= 120:
            score += 8
        elif ann_pf <= 250:
            score += 4

    # 3) 30D growth momentum (0..20)
    if fees_chg_30d is not None:
        if fees_chg_30d >= 30:
            score += 20
        elif fees_chg_30d >= 10:
            score += 16
        elif fees_chg_30d >= -5:
            score += 11
        elif fees_chg_30d >= -25:
            score += 6
        else:
            score += 2
    else:
        score += 8

    # 4) TVL depth (0..15)
    if tvl_usd >= 5_000_000_000:
        score += 15
    elif tvl_usd >= 1_000_000_000:
        score += 12
    elif tvl_usd >= 300_000_000:
        score += 9
    elif tvl_usd >= 50_000_000:
        score += 5

    # 5) Revenue capture ratio (0..15)
    if capture is not None:
        if capture >= 50:
            score += 15
        elif capture >= 25:
            score += 11
        elif capture >= 10:
            score += 7
        elif capture > 0:
            score += 4

    final_score = int(round(clamp(score, 0, 100)))
    if final_score >= 75:
        tier = "A_TIER_VALUE"
    elif final_score >= 50:
        tier = "SOLID_FUNDAMENTAL"
    else:
        tier = "SPECULATIVE"
    return (
        round_num(ann_pf, 1) if ann_pf is not None else None,
        round_num(ann_pr, 1) if ann_pr is not None else None,
        round_num(capture, 1) if capture is not None else None,
        final_score,
        tier,
    )


def collect_protocol_fundamentals(
    tickers: dict[str, dict[str, float]],
    mcaps: dict[str, dict[str, float]],
) -> list[dict[str, Any]]:
    fees_resp = fetch_json(
        "https://api.llama.fi/overview/fees?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true",
        timeout=12,
        retries=1,
    )
    rev_resp = fetch_json(
        "https://api.llama.fi/overview/fees?dataType=dailyRevenue&excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true",
        timeout=12,
        retries=0,
    )
    prots_resp = fetch_json("https://api.llama.fi/protocols", timeout=12, retries=0)
    chains_resp = fetch_json("https://api.llama.fi/v2/chains", timeout=10, retries=0)

    fees_list = fees_resp.get("protocols", []) if isinstance(fees_resp, dict) else []
    rev_list = rev_resp.get("protocols", []) if isinstance(rev_resp, dict) else []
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
            if es in slug_set:
                return True
            return False

        f_hits = [p for p in fees_list if _matches(p)]
        r_hits = [p for p in rev_list if _matches(p)]

        fees_24h = sum(float(p.get("total24h") or 0.0) for p in f_hits)
        fees_30d = sum(float(p.get("total30d") or 0.0) for p in f_hits)
        rev_30d = sum(float(p.get("total30d") or 0.0) for p in r_hits)

        # Weighted 30D change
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
        fees_chg_30d = (w_sum / w_tot) if w_tot > 0 else None

        if chain_name and chain_name in chains_map:
            tvl_usd = chains_map[chain_name]
        else:
            p_hits = [p for p in prots_list if _matches(p)]
            tvl_usd = sum(float(p.get("tvl") or 0.0) for p in p_hits)

        tk = tickers.get(sym, {})
        mc = mcaps.get(sym, {})
        px = float(tk.get("price") or mc.get("price") or 0.0)
        chg24 = float(tk.get("change24h") or mc.get("change24h") or 0.0)
        mcap_usd = float(mc.get("mcap") or 0.0)
        if mcap_usd <= 0:
            for p in prots_list:
                if _matches(p) and p.get("mcap"):
                    try:
                        mcap_usd = max(mcap_usd, float(p["mcap"]))
                    except (ValueError, TypeError):
                        pass

        if fees_30d <= 0 and tvl_usd <= 0:
            continue

        ann_pf, ann_pr, capture, quality_score, tier = compute_spot_quality(
            fees_30d, rev_30d, fees_chg_30d, tvl_usd, mcap_usd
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
            "feesChange30dPct": round_num(fees_chg_30d, 2) if fees_chg_30d is not None else None,
            "tvlUsd": round_num(tvl_usd, 0),
            "annualizedPF": ann_pf,
            "annualizedPR": ann_pr,
            "revenueCapturePct": capture,
            "spotQualityScore": quality_score,
            "tier": tier,
        })

    results.sort(key=lambda x: (x["spotQualityScore"], x["fees30dUsd"]), reverse=True)
    return results


def _last_friday_of_month_utc(year: int, month: int) -> datetime:
    last_day = calendar.monthrange(year, month)[1]
    d = datetime(year, month, last_day, 8, 0, 0, tzinfo=timezone.utc)
    diff = (d.weekday() - 4) % 7
    return d - timedelta(days=diff)


def build_macro_calendar(now_ms: int) -> list[dict[str, Any]]:
    now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    win_before_ms = 90 * 60_000
    win_after_ms = 30 * 60_000
    events: list[dict[str, Any]] = []

    for eid, kind, title, title_vi, iso_str, impact in EXPLICIT_MACRO_EVENTS:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        ts_ms = int(dt.timestamp() * 1000)
        note, note_vi = EVENT_NOTES[kind]
        events.append({
            "id": eid,
            "kind": kind,
            "title": title,
            "titleVi": title_vi,
            "timestampMs": ts_ms,
            "dateIso": iso_str,
            "impact": impact,
            "blackoutStartMs": ts_ms - win_before_ms,
            "blackoutEndMs": ts_ms + win_after_ms,
            "note": note,
            "noteVi": note_vi,
        })

    # Always add monthly Options Expiry for current and next 3 months
    for delta in (0, 1, 2, 3):
        m = now_dt.month + delta
        y = now_dt.year
        while m > 12:
            m -= 12
            y += 1
        fri = _last_friday_of_month_utc(y, m)
        ts_ms = int(fri.timestamp() * 1000)
        note, note_vi = EVENT_NOTES["OPTIONS_EXPIRY"]
        events.append({
            "id": f"expiry-{y}-{m:02d}",
            "kind": "OPTIONS_EXPIRY",
            "title": "Monthly BTC & ETH Options Expiry (Deribit)",
            "titleVi": "Đáo hạn quyền chọn BTC & ETH hàng tháng",
            "timestampMs": ts_ms,
            "dateIso": fri.isoformat().replace("+00:00", "Z"),
            "impact": "HIGH",
            "blackoutStartMs": ts_ms - win_before_ms,
            "blackoutEndMs": ts_ms + win_after_ms,
            "note": note,
            "noteVi": note_vi,
        })

    # Rule-based fallback for dates beyond explicit schedule
    cutoff = now_ms - 6 * 3_600_000
    future_events = [e for e in events if e["blackoutEndMs"] >= cutoff]
    if len([e for e in future_events if e["kind"] in ("CPI", "FOMC", "NFP")]) < 2:
        for delta in (0, 1, 2):
            m = now_dt.month + delta
            y = now_dt.year
            while m > 12:
                m -= 12
                y += 1
            for kind, day, hour, title, title_vi in (
                ("NFP", 5, 13, "US Non-Farm Payrolls (NFP)", "Bảng lương Phi Nông Nghiệp Mỹ (NFP)"),
                ("CPI", 12, 13, "US CPI Inflation Report", "Công bố lạm phát CPI Mỹ"),
                ("FOMC", 18, 19, "Fed FOMC Rate Decision & Powell Press", "Họp lãi suất Fed (FOMC) & họp báo Powell"),
                ("PCE", 26, 13, "US Core PCE Price Index", "Chỉ số lạm phát lõi PCE Mỹ"),
            ):
                last_day = calendar.monthrange(y, m)[1]
                dt = datetime(y, m, min(day, last_day), hour, 30 if kind != "FOMC" else 0, 0, tzinfo=timezone.utc)
                ts_ms = int(dt.timestamp() * 1000)
                if ts_ms + win_after_ms < cutoff:
                    continue
                note, note_vi = EVENT_NOTES[kind]
                future_events.append({
                    "id": f"rule-{kind.lower()}-{y}-{m:02d}",
                    "kind": kind,
                    "title": title,
                    "titleVi": title_vi,
                    "timestampMs": ts_ms,
                    "dateIso": dt.isoformat().replace("+00:00", "Z"),
                    "impact": "HIGH",
                    "blackoutStartMs": ts_ms - win_before_ms,
                    "blackoutEndMs": ts_ms + win_after_ms,
                    "note": note,
                    "noteVi": note_vi,
                })

    future_events.sort(key=lambda x: x["timestampMs"])
    return future_events[:8]


def get_event_blackout_state(now_ms: int, events: list[dict[str, Any]]) -> dict[str, Any]:
    active_ev = None
    next_ev = None
    for ev in events:
        if ev["blackoutStartMs"] <= now_ms <= ev["blackoutEndMs"]:
            active_ev = ev
            break
    for ev in events:
        if ev["timestampMs"] >= now_ms:
            next_ev = ev
            break
    if active_ev is not None:
        mins_end = max(0, int(round((active_ev["blackoutEndMs"] - now_ms) / 60_000.0)))
        mins_next = int(round((active_ev["timestampMs"] - now_ms) / 60_000.0))
        return {
            "status": "BLACKOUT_ACTIVE",
            "isBlackoutActive": True,
            "activeEvent": active_ev,
            "nextEvent": next_ev or active_ev,
            "minutesToNextEvent": mins_next,
            "minutesToBlackoutEnd": mins_end,
            "windowMinutesBefore": 90,
            "windowMinutesAfter": 30,
            "evaluatedAtMs": now_ms,
        }
    if next_ev is not None:
        mins_to = int(round((next_ev["timestampMs"] - now_ms) / 60_000.0))
        status = "PRE_EVENT_CAUTION" if 90 < mins_to <= 360 else "CLEAR"
        return {
            "status": status,
            "isBlackoutActive": False,
            "activeEvent": None,
            "nextEvent": next_ev,
            "minutesToNextEvent": mins_to,
            "minutesToBlackoutEnd": None,
            "windowMinutesBefore": 90,
            "windowMinutesAfter": 30,
            "evaluatedAtMs": now_ms,
        }
    return {
        "status": "CLEAR",
        "isBlackoutActive": False,
        "activeEvent": None,
        "nextEvent": None,
        "minutesToNextEvent": None,
        "minutesToBlackoutEnd": None,
        "windowMinutesBefore": 90,
        "windowMinutesAfter": 30,
        "evaluatedAtMs": now_ms,
    }


def derive_bot_hints(
    tradfi_macro: dict[str, Any],
    unlocks: list[dict[str, Any]],
    protocols: list[dict[str, Any]],
    event_blackout: dict[str, Any],
) -> dict[str, Any]:
    regime = tradfi_macro["regime"]
    defensive = bool(tradfi_macro["defensiveMode"])
    blackout = bool(event_blackout["isBlackoutActive"])
    spot_mult = 1.0 if regime == "RISK_ON" else 0.65 if regime == "CAUTION" else 0.35
    return {
        "macroRegime": regime,
        "defensiveMode": defensive,
        "blackoutActive": blackout,
        "blockNewFuturesEntries": blackout,
        "spotSizeMultiplier": spot_mult,
        "avoidSpotSymbols": [u["symbol"] for u in unlocks if u["shockLevel"] in ("EXTREME_SHOCK", "HIGH_SHOCK")][:8],
        "postUnlockSqueezeWatchSymbols": [u["symbol"] for u in unlocks if u["shockLevel"] == "POST_UNLOCK_SQUEEZE_WATCH"][:8],
        "topSpotQualitySymbols": [p["symbol"] for p in protocols if p["tier"] == "A_TIER_VALUE"][:8],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="GOAT TAB-04 Tokenomics & Macro Collector")
    parser.add_argument("--out-dir", required=True, help="Output directory for tokenomics-macro.json")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    now_ms = int(time.time() * 1000)

    tradfi_macro = collect_tradfi_macro(now_ms)
    btc_1h, cme_src = fetch_btc_klines_1h(limit=200)
    cme_gap = compute_cme_weekend_gap(btc_1h, now_ms, cme_src)
    tickers = fetch_spot_tickers()
    mcaps = fetch_coinlore_mcaps()
    unlocks = collect_cliff_unlocks(tickers, mcaps, now_ms)
    protocols = collect_protocol_fundamentals(tickers, mcaps)
    upcoming_events = build_macro_calendar(now_ms)
    event_blackout = get_event_blackout_state(now_ms, upcoming_events)
    bot_hints = derive_bot_hints(tradfi_macro, unlocks, protocols, event_blackout)

    avail_assets = sum(1 for a in tradfi_macro["assets"] if a.get("available"))
    quality = "FULL" if (avail_assets >= 4 and len(protocols) >= 8 and len(unlocks) >= 4) else (
        "LIVE_EDGE" if (avail_assets >= 1 or len(protocols) >= 3) else "DEGRADED"
    )

    payload = {
        "updatedAt": now_ms,
        "source": "kronos-feed",
        "telemetryQuality": quality,
        "tradfiMacro": tradfi_macro,
        "cmeGap": cme_gap,
        "unlocks": unlocks,
        "protocols": protocols,
        "eventBlackout": event_blackout,
        "upcomingEvents": upcoming_events,
        "botHints": bot_hints,
    }

    out_path = out_dir / "tokenomics-macro.json"
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    out_path.write_text(serialized, encoding="utf-8")
    size_kb = len(serialized.encode("utf-8")) / 1024.0
    print(
        f"[tokenomics-macro] wrote {out_path} ({size_kb:.1f} KB) "
        f"| quality={quality} | tradfi={avail_assets}/6 score={tradfi_macro['score']} ({tradfi_macro['regime']}) "
        f"| cme={cme_gap['status']} ({cme_gap['gapPct']:+.2f}%) "
        f"| unlocks={len(unlocks)} | protocols={len(protocols)} | blackout={event_blackout['status']}"
    )


if __name__ == "__main__":
    main()
