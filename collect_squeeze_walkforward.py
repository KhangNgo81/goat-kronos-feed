#!/usr/bin/env python3
"""
GOAT OI Squeeze Bot V3 — Automated 70/30 Walk-Forward Backtest Collector ($0/month)
Pure Python 3.11+ stdlib (zero extra dependencies).
- Preserves previous JSON from orphan `feed` branch if younger than `--refresh-hours` (default 6h)
  so 20-minute Kronos runs stay fast and never wipe `squeeze-walkforward.json`.
- When due (or `--force`), fetches real historical 1H candles + Gate.io `contract_stats`
  (OI, L/S ratio, top-trader L/S) + BTC regime across Top 24 liquid crypto USDT perpetuals,
  simulates conservative SL-first 3-stage TP trades (Dynamic Friction + 8H funding),
  trains V3 Hierarchical Empirical Bayes E[R] weights strictly on IS 70%,
  and evaluates Baseline / V2.2 Adaptive / V3 Bayesian strictly on OOS 30%.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import random
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; GOAT-SqueezeWalkForward/3.0)"
DEFAULT_PREV_URL = (
    "https://raw.githubusercontent.com/KhangNgo81/goat-kronos-feed/feed/data/squeeze-walkforward.json"
)
HTTP_TIMEOUT_SEC = 10

EXCLUDED_BASES = {
    "BTC", "ETH", "USDT", "USDC", "FDUSD", "TUSD", "USDE", "DAI", "BUSD", "USDP",
    "PYUSD", "USD1", "USDD", "FRAX", "LUSD", "GUSD", "RLUSD", "USD0",
    "PAXG", "XAU", "XAG", "XAUT", "GOLD", "SILVER", "CL", "WTI", "BRENT", "OIL", "USO",
    "WBTC", "WBETH", "STETH", "BNSOL", "CBETH", "RETH",
    "ANT", "ANTHROPIC", "OPENAI", "SPACEX", "STRIPE", "SKHY", "SAMSUNG", "TSM", "TSMC",
    "ASML", "ARM", "AVGO", "MU", "SNDK", "CRWV", "NVDA", "MSTR", "SOXL", "KORU",
    "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOG", "GOOGL", "SPY", "QQQ", "COIN",
    "HOOD", "PLTR", "AMD", "NFLX", "INTC", "BABA", "GME", "AMC",
    "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "DXY", "TRY", "BRL",
    "SPX500", "NAS100", "US100", "US500", "US30",
}

SYM_RE = re.compile(r"^[A-Z0-9]{2,12}$")


def clamp(v: float, lo: float, hi: float) -> float:
    if not math.isfinite(v):
        return lo
    return max(lo, min(hi, v))


def fetch_json(url: str, timeout: int = HTTP_TIMEOUT_SEC, retries: int = 2) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise urllib.error.HTTPError(url, resp.status, "non-200", resp.headers, None)
                return json.loads(resp.read().decode("utf-8"))
        except Exception as err:
            last_err = err
            if attempt < retries:
                time.sleep(0.35 * (attempt + 1))
    raise last_err if last_err else RuntimeError(f"Failed fetching {url}")


def try_preserve_previous(prev_url: str, out_path: Path, refresh_hours: float) -> bool:
    if refresh_hours <= 0:
        return False
    try:
        prev = fetch_json(prev_url, timeout=6, retries=1)
        if not isinstance(prev, dict):
            return False
        updated_at = float(prev.get("updatedAt", 0))
        age_hours = (time.time() * 1000.0 - updated_at) / 3_600_000.0
        if (
            updated_at > 0
            and 0 <= age_hours < refresh_hours
            and isinstance(prev.get("oosSummary"), dict)
            and prev.get("version") == "3.0"
        ):
            out_path.write_text(json.dumps(prev, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            print(f"[walkforward] Preserved cached feed (age {age_hours:.2f}h < {refresh_hours:.1f}h).")
            return True
    except Exception as err:
        print(f"[walkforward] No reusable cached feed ({err}); running fresh backtest.")
    return False


def classify_regime(btc_1h: float, btc_24h: float, breadth_green: float) -> str:
    if abs(btc_1h) >= 2.8 or abs(btc_24h) >= 7.0:
        return "VOL_SHOCK"
    if btc_24h <= -3.0 or (btc_1h <= -1.2 and breadth_green <= 35.0):
        return "CASCADE_DOWN"
    if btc_24h >= 2.2 or (btc_1h >= 0.9 and breadth_green >= 62.0):
        return "SQUEEZE_TREND_UP"
    return "CHOP_RANGE"


def compute_dynamic_friction_pct(atr_1h_pct: float, notional_usd: float, depth_2pct_usd: float) -> float:
    atr = clamp(atr_1h_pct, 0.5, 10.0)
    depth = max(25_000.0, depth_2pct_usd)
    impact = min(2.0, max(0.0, notional_usd) / depth)
    return round(clamp(0.10 + 0.08 * atr + 0.25 * impact, 0.12, 1.25), 3)


def extract_factor_buckets(sig: dict[str, Any]) -> list[tuple[str, str]]:
    is_short = sig["side"] == "SHORT"
    dir_p24 = -sig["p24"] if is_short else sig["p24"]
    dir_ema = -sig["ema"] if is_short else sig["ema"]

    if dir_p24 > 15.0 or dir_ema > 2.0:
        ext_lbl = "ext:high"
    elif dir_p24 <= 6.0 and dir_ema <= 1.2:
        ext_lbl = "ext:base"
    else:
        ext_lbl = "ext:mid"

    oi_1h = sig["oi1h"]
    if oi_1h < 0.0:
        oi_lbl = "oi:drain"
    elif oi_1h >= 3.0 and sig["vol1h"] >= 20.0:
        oi_lbl = "oi:strong"
    else:
        oi_lbl = "oi:steady"

    fund = sig["funding8h"]
    adverse = fund < -0.005 if is_short else fund > 0.005
    favor = fund >= 0.01 if is_short else fund <= -0.01
    crowd_lbl = "crowd:adverse" if adverse else ("crowd:favor" if favor else "crowd:neutral")

    depth = sig["depthUsd"]
    if 0 < depth < 120_000.0:
        liq_lbl = "liq:thin"
    elif depth >= 300_000.0:
        liq_lbl = "liq:deep"
    else:
        liq_lbl = "liq:mid"

    return [
        ("EXTENSION", ext_lbl),
        ("OI_MOMENTUM", oi_lbl),
        ("CROWDING", crowd_lbl),
        ("LIQUIDITY", liq_lbl),
    ]


def train_bayesian_weights(is_signals: list[dict[str, Any]], now_ms: float) -> dict[str, tuple[float, float]]:
    """
    Returns map: bucket_key -> (effective_n, score_delta)
    Hierarchy: (Regime, Side, Group, Label) -> (GLOBAL, Side, Group, Label) -> Side Prior
    Half-life 25d, Winsorized R in [-1.5, +3.5], m = 20.
    """
    half_life_ms = 25.0 * 86_400_000.0
    m = 20.0
    side_acc: dict[str, list[float]] = {}
    global_acc: dict[str, list[Any]] = {}
    regime_acc: dict[str, list[Any]] = {}

    for sig in is_signals:
        age_ms = max(0.0, now_ms - sig["ts"])
        w = math.pow(0.5, age_ms / half_life_ms)
        r = clamp(sig["netR"], -1.5, 3.5)
        side = sig["side"]
        regime = sig["regime"]

        sp = side_acc.setdefault(side, [0.0, 0.0])
        sp[0] += w
        sp[1] += w * r

        for grp, lbl in extract_factor_buckets(sig):
            gk = f"GLOBAL|{side}|{grp}|{lbl}"
            ga = global_acc.setdefault(gk, [side, 0.0, 0.0])
            ga[1] += w
            ga[2] += w * r

            rk = f"{regime}|{side}|{grp}|{lbl}"
            ra = regime_acc.setdefault(rk, [side, gk, 0.0, 0.0])
            ra[2] += w
            ra[3] += w * r

    def side_mu(s: str) -> float:
        st = side_acc.get(s)
        return (st[1] / st[0]) if (st and st[0] > 0) else 0.0

    weights: dict[str, tuple[float, float]] = {}
    global_smoothed: dict[str, float] = {}

    for gk, (side, w_sum, wr_sum) in global_acc.items():
        p_mu = side_mu(side)
        sm = (wr_sum + m * p_mu) / (w_sum + m)
        global_smoothed[gk] = sm
        delta = clamp(round((sm - p_mu) * 12.0, 1), -4.5, 3.5) if w_sum >= 3.0 else 0.0
        weights[gk] = (w_sum, delta)

    for rk, (side, gk, w_sum, wr_sum) in regime_acc.items():
        p_mu = global_smoothed.get(gk, side_mu(side))
        base_mu = side_mu(side)
        sm = (wr_sum + m * p_mu) / (w_sum + m)
        delta = clamp(round((sm - base_mu) * 12.0, 1), -4.5, 3.5) if w_sum >= 3.0 else 0.0
        weights[rk] = (w_sum, delta)

    return weights


def score_bayesian_delta(sig: dict[str, Any], weights: dict[str, tuple[float, float]]) -> float:
    total = 0.0
    for grp, lbl in extract_factor_buckets(sig):
        rk = f"{sig['regime']}|{sig['side']}|{grp}|{lbl}"
        gk = f"GLOBAL|{sig['side']}|{grp}|{lbl}"
        r_rec = weights.get(rk)
        g_rec = weights.get(gk)
        chosen = r_rec if (r_rec and r_rec[0] >= 5.0) else g_rec
        if chosen and chosen[0] >= 3.0:
            total += chosen[1]
    return clamp(round(total, 1), -12.0, 10.0)


def compute_metrics(rs: list[float], with_ci: bool = False) -> dict[str, Any]:
    n = len(rs)
    if n == 0:
        out: dict[str, Any] = {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "breakevens": 0,
            "winRatePct": 0.0,
            "netR": 0.0,
            "avgR": 0.0,
            "profitFactor": 0.0,
            "maxDrawdownR": 0.0,
        }
        if with_ci:
            out["ci95LowR"] = 0.0
            out["ci95HighR"] = 0.0
        return out

    wins = sum(1 for r in rs if r > 0.12)
    losses = sum(1 for r in rs if r < -0.12)
    be = n - wins - losses
    decided = wins + losses
    gross_pos = sum(r for r in rs if r > 0)
    gross_neg = sum(abs(r) for r in rs if r < 0)
    net_r = sum(rs)
    peak = 0.0
    cum = 0.0
    max_dd = 0.0
    for r in rs:
        cum += r
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd

    out = {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "breakevens": be,
        "winRatePct": round((wins / decided) * 100.0, 1) if decided > 0 else 0.0,
        "netR": round(net_r, 2),
        "avgR": round(net_r / n, 2),
        "profitFactor": round(gross_pos / gross_neg, 2) if gross_neg > 0 else (99.0 if gross_pos > 0 else 0.0),
        "maxDrawdownR": round(max_dd, 2),
    }

    if with_ci and n >= 5:
        rng = random.Random(42)
        means: list[float] = []
        for _ in range(300):
            sample = [rs[rng.randrange(n)] for _ in range(n)]
            means.append(sum(sample) / n)
        means.sort()
        out["ci95LowR"] = round(means[int(0.025 * len(means))], 2)
        out["ci95HighR"] = round(means[int(0.975 * len(means))], 2)
    elif with_ci:
        out["ci95LowR"] = out["avgR"]
        out["ci95HighR"] = out["avgR"]

    return out


def fetch_symbol_history(
    sym: str,
    funding_pct: float,
    est_depth_usd: float,
    btc_by_ts: dict[int, float],
    breadth_by_ts: dict[int, float],
) -> list[dict[str, Any]]:
    try:
        klines = fetch_json(
            f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract={sym}_USDT&interval=1h&limit=360"
        )
        stats = fetch_json(
            f"https://api.gateio.ws/api/v4/futures/usdt/contract_stats?contract={sym}_USDT&interval=1h&limit=200"
        )
    except Exception:
        return []

    if not isinstance(klines, list) or len(klines) < 60 or not isinstance(stats, list) or len(stats) < 40:
        return []

    stat_map: dict[int, dict[str, float]] = {}
    for s in stats:
        t = int(s.get("time", 0)) // 3600 * 3600
        if t <= 0:
            continue
        stat_map[t] = {
            "oi": float(s.get("open_interest_usd") or 0.0),
            "lsr": float(s.get("lsr_account") or 1.0),
            "top_lsr": float(s.get("top_lsr_account") or 1.0),
            "top_size": float(s.get("top_lsr_size") or 1.0),
        }

    signals: list[dict[str, Any]] = []
    i = 26
    end_idx = len(klines) - 13
    while i < end_idx:
        b = klines[i]
        t_sec = int(b["t"])
        t_hr = t_sec // 3600 * 3600
        st = stat_map.get(t_hr)
        st_prev = stat_map.get(t_hr - 3600)
        if not st or not st_prev or st_prev["oi"] <= 0:
            i += 1
            continue

        cur_close = float(b["c"])
        prev_close = float(klines[i - 1]["c"])
        p24_close = float(klines[i - 24]["c"])
        if cur_close <= 0 or prev_close <= 0 or p24_close <= 0:
            i += 1
            continue

        p1h = ((cur_close - prev_close) / prev_close) * 100.0
        p24 = ((cur_close - p24_close) / p24_close) * 100.0
        oi1h = ((st["oi"] - st_prev["oi"]) / st_prev["oi"]) * 100.0

        cur_v = float(b.get("sum") or b.get("v") or 0.0)
        prev_v = float(klines[i - 1].get("sum") or klines[i - 1].get("v") or 0.0)
        vol1h = ((cur_v - prev_v) / prev_v) * 100.0 if prev_v > 0 else 0.0

        side: str | None = None
        if st["lsr"] < 1.05 and st["top_lsr"] < 1.1 and oi1h >= 0.8 and p1h >= 0.35:
            side = "LONG"
        elif st["lsr"] >= 1.35 and st["top_lsr"] >= 1.25 and oi1h >= 0.8 and p1h <= -0.35:
            side = "SHORT"

        if side is None:
            i += 1
            continue

        # Compute 14H ATR% and 20H EMA distance
        trs: list[float] = []
        for k_idx in range(i - 13, i + 1):
            kb = klines[k_idx]
            kh = float(kb["h"])
            kl = float(kb["l"])
            pc = float(klines[k_idx - 1]["c"])
            trs.append(max(kh - kl, abs(kh - pc), abs(kl - pc)))
        atr_pct = clamp((sum(trs) / len(trs) / cur_close) * 100.0, 0.6, 8.5)
        closes = [float(klines[k_idx]["c"]) for k_idx in range(max(0, i - 20), i + 1)]
        ema = closes[0]
        alpha = 2.0 / (min(20, len(closes)) + 1.0)
        for c in closes[1:]:
            ema = c * alpha + ema * (1.0 - alpha)
        atr_abs = max(cur_close * (atr_pct / 100.0), cur_close * 0.004)
        ema_dist = (cur_close - ema) / atr_abs

        # Rough heuristic score mimicking GOAT V3 Squeeze Conviction (0..100)
        oi_pts = clamp(12.0 + oi1h * 2.5, 0.0, 24.0)
        crowd_pts = (
            clamp((1.15 - st["lsr"]) * 28.0, 0.0, 20.0)
            if side == "LONG"
            else clamp((st["lsr"] - 1.2) * 18.0, 0.0, 20.0)
        )
        mom_pts = clamp(abs(p1h) * 4.5 + max(0.0, vol1h) * 0.08, 0.0, 18.0)
        base_pts = 20.0 + (8.0 if ((side == "LONG" and funding_pct <= 0) or (side == "SHORT" and funding_pct > 0)) else 0.0)
        raw_score = clamp(round(base_pts + oi_pts + crowd_pts + mom_pts), 0, 100)

        btc_cur = btc_by_ts.get(t_hr, 0.0)
        btc_1 = btc_by_ts.get(t_hr - 3600, btc_cur)
        btc_24 = btc_by_ts.get(t_hr - 24 * 3600, btc_cur)
        btc_1h = ((btc_cur - btc_1) / btc_1) * 100.0 if btc_1 > 0 else 0.0
        btc_24h = ((btc_cur - btc_24) / btc_24) * 100.0 if btc_24 > 0 else 0.0
        breadth = breadth_by_ts.get(t_hr, 50.0)
        regime = classify_regime(btc_1h, btc_24h, breadth)

        # Conservative SL-first 3-stage TP simulation (TP1 50% -> BE, TP2 +25% -> SL@TP1, 25% hold to +12h)
        sl_pct = clamp(atr_pct * 1.6, 2.0, 6.0)
        dir_s = -1.0 if side == "SHORT" else 1.0
        sl_px = cur_close * (1.0 - dir_s * (sl_pct / 100.0))
        tp1_px = cur_close * (1.0 + dir_s * ((sl_pct * 1.5) / 100.0))
        tp2_px = cur_close * (1.0 + dir_s * ((sl_pct * 3.0) / 100.0))
        be_px = cur_close * (1.0 + dir_s * 0.0015)

        tp1_hit = False
        tp2_hit = False
        active_sl = sl_px
        realized_pct = 0.0
        rem_frac = 1.0
        hold_hours = 12
        funding_acc_pct = 0.0

        for j in range(i + 1, min(i + 13, len(klines))):
            fb = klines[j]
            fh = float(fb["h"])
            fl = float(fb["l"])
            fc = float(fb["c"])
            ft = int(fb["t"])

            # 8H funding settlement accrual
            if (ft // 28800) > (int(klines[j - 1]["t"]) // 28800):
                funding_acc_pct += -dir_s * funding_pct * rem_frac

            sl_hit = (fl <= active_sl) if dir_s > 0 else (fh >= active_sl)
            if sl_hit:
                realized_pct += rem_frac * dir_s * ((active_sl - cur_close) / cur_close) * 100.0
                rem_frac = 0.0
                hold_hours = j - i
                break

            if not tp1_hit:
                hit_1 = (fh >= tp1_px) if dir_s > 0 else (fl <= tp1_px)
                if hit_1:
                    tp1_hit = True
                    realized_pct += 0.5 * (sl_pct * 1.5)
                    rem_frac = 0.5
                    active_sl = be_px

            if tp1_hit and not tp2_hit:
                hit_2 = (fh >= tp2_px) if dir_s > 0 else (fl <= tp2_px)
                if hit_2:
                    tp2_hit = True
                    realized_pct += 0.25 * (sl_pct * 3.0)
                    rem_frac = 0.25
                    active_sl = tp1_px

        if rem_frac > 0:
            last_c = float(klines[min(i + 12, len(klines) - 1)]["c"])
            realized_pct += rem_frac * dir_s * ((last_c - cur_close) / cur_close) * 100.0

        notional_usd = 350.0
        friction_pct = compute_dynamic_friction_pct(atr_pct, notional_usd, est_depth_usd)
        net_pct = realized_pct - friction_pct + funding_acc_pct
        net_r = round(net_pct / sl_pct, 3)

        signals.append(
            {
                "ts": t_sec * 1000,
                "symbol": sym,
                "side": side,
                "regime": regime,
                "rawScore": raw_score,
                "p24": round(p24, 2),
                "ema": round(ema_dist, 2),
                "oi1h": round(oi1h, 2),
                "vol1h": round(vol1h, 1),
                "funding8h": round(funding_pct, 4),
                "depthUsd": round(est_depth_usd),
                "atrPct": round(atr_pct, 2),
                "lsr": round(st["lsr"], 2),
                "topLsr": round(st["top_lsr"], 2),
                "holdHours": hold_hours,
                "tp1Hit": tp1_hit,
                "netR": net_r,
            }
        )
        i += 6  # 6h per-coin dedupe (prevents autocorrelated duplicate samples)

    return signals


def simulate_v3_portfolio_heat(signals: list[dict[str, Any]], weights: dict[str, tuple[float, float]]) -> list[float]:
    active: list[tuple[int, str, float, bool]] = []  # (close_ts_ms, side, risk_pct, tp1_hit)
    rs: list[float] = []
    cap_pct = 6.0
    base_risk_pct = 1.5

    for s in signals:
        delta = score_bayesian_delta(s, weights)
        adj_score = s["rawScore"] + delta
        if adj_score < 62:
            continue

        # Release closed positions
        active = [a for a in active if a[0] > s["ts"]]
        unprot_same = [a for a in active if a[1] == s["side"] and not a[3]]
        cur_heat = sum(a[2] for a in unprot_same)
        size_mult = 0.5 if len(unprot_same) >= 2 else 1.0
        eff_risk = base_risk_pct * size_mult
        if cur_heat + eff_risk > cap_pct:
            continue

        close_ts = s["ts"] + int(s["holdHours"]) * 3_600_000
        active.append((close_ts, s["side"], eff_risk, bool(s["tp1Hit"])))
        rs.append(round(s["netR"] * size_mult, 3))

    return rs


def run_walkforward(out_path: Path) -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    contracts = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/contracts")
    tickers = fetch_json("https://api.gateio.ws/api/v4/futures/usdt/tickers")
    btc_bars = fetch_json(
        "https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=BTC_USDT&interval=1h&limit=360"
    )

    btc_by_ts: dict[int, float] = {}
    if isinstance(btc_bars, list):
        for b in btc_bars:
            btc_by_ts[int(b["t"]) // 3600 * 3600] = float(b["c"])

    fund_map: dict[str, float] = {}
    for c in contracts if isinstance(contracts, list) else []:
        name = str(c.get("name", ""))
        if name.endswith("_USDT"):
            fund_map[name[:-5].upper()] = float(c.get("funding_rate") or 0.0) * 100.0

    # Pick Top 24 liquid crypto USDT perp symbols (excl. BTC/ETH/TradFi/stables)
    ranked: list[tuple[float, str, float]] = []
    green_now = 0
    total_now = 0
    for tk in tickers if isinstance(tickers, list) else []:
        contract = str(tk.get("contract", ""))
        if not contract.endswith("_USDT"):
            continue
        chg = float(tk.get("change_percentage") or 0.0)
        total_now += 1
        if chg > 0:
            green_now += 1
        sym = contract[:-5].upper()
        if sym in EXCLUDED_BASES or not SYM_RE.match(sym):
            continue
        vol_q = float(tk.get("volume_24h_quote") or 0.0)
        if vol_q < 5_000_000:
            continue
        est_depth = clamp(vol_q * 0.0025, 80_000.0, 2_000_000.0)
        ranked.append((vol_q, sym, est_depth))

    ranked.sort(reverse=True)
    selected = ranked[:24]
    breadth_default = (green_now / total_now) * 100.0 if total_now > 0 else 50.0
    breadth_by_ts = {ts: breadth_default for ts in btc_by_ts}

    all_signals: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = [
            pool.submit(fetch_symbol_history, sym, fund_map.get(sym, 0.0), depth, btc_by_ts, breadth_by_ts)
            for _vol, sym, depth in selected
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                all_signals.extend(fut.result())
            except Exception:
                continue

    all_signals.sort(key=lambda x: x["ts"])
    split_idx = int(len(all_signals) * 0.7)
    is_sigs = all_signals[:split_idx]
    oos_sigs = all_signals[split_idx:]

    weights = train_bayesian_weights(is_sigs, now_ms)

    # Evaluate 3 strategies on IS & OOS
    def is_base_ok(s: dict[str, Any]) -> bool:
        return s["rawScore"] >= 70 and (s["lsr"] < 1.0 if s["side"] == "LONG" else s["lsr"] >= 1.5)

    def is_v2_ok(s: dict[str, Any]) -> bool:
        return s["rawScore"] >= 62

    base_is_rs = [s["netR"] for s in is_sigs if is_base_ok(s)]
    v2_is_rs = [s["netR"] for s in is_sigs if is_v2_ok(s)]
    v3_is_rs = simulate_v3_portfolio_heat(is_sigs, weights)

    base_oos_rs = [s["netR"] for s in oos_sigs if is_base_ok(s)]
    v2_oos_rs = [s["netR"] for s in oos_sigs if is_v2_ok(s)]
    v3_oos_rs = simulate_v3_portfolio_heat(oos_sigs, weights)

    oos_base_m = compute_metrics(base_oos_rs, with_ci=True)
    oos_v2_m = compute_metrics(v2_oos_rs, with_ci=True)
    oos_v3_m = compute_metrics(v3_oos_rs, with_ci=True)

    # Per-regime OOS breakdown (using V3 filtered entries)
    reg_buckets: dict[str, list[float]] = {}
    for s in oos_sigs:
        if s["rawScore"] + score_bayesian_delta(s, weights) >= 62:
            reg_buckets.setdefault(s["regime"], []).append(s["netR"])

    by_regime_oos = []
    for reg in ("SQUEEZE_TREND_UP", "CHOP_RANGE", "CASCADE_DOWN", "VOL_SHOCK"):
        rs = reg_buckets.get(reg, [])
        if not rs:
            continue
        rm = compute_metrics(rs, with_ci=False)
        by_regime_oos.append(
            {
                "regime": reg,
                "trades": rm["trades"],
                "winRatePct": rm["winRatePct"],
                "avgR": rm["avgR"],
                "netR": rm["netR"],
            }
        )

    delta_r = round(oos_v3_m["netR"] - oos_v2_m["netR"], 2)
    if oos_v3_m["trades"] >= 20 and oos_v3_m["avgR"] > 0.15 and delta_r >= 0:
        verdict = "EDGE_CONFIRMED"
        verdict_vi = "Đạt chuẩn +EV trên OOS 30%"
        verdict_en = "Positive OOS edge confirmed"
    elif oos_v3_m["trades"] >= 20 and oos_v3_m["avgR"] <= 0:
        verdict = "REGIME_WEAK"
        verdict_vi = "Pha thị trường yếu — giữ vốn nhỏ"
        verdict_en = "Weak regime — keep sizing defensive"
    else:
        verdict = "COLLECTING_SAMPLE"
        verdict_vi = "Đang tích lũy mẫu OOS"
        verdict_en = "Collecting OOS sample"

    report: dict[str, Any] = {
        "version": "3.0",
        "updatedAt": now_ms,
        "windowHours": 360,
        "symbolsScanned": len(selected),
        "totalSignals": len(all_signals),
        "isSignals": len(is_sigs),
        "oosSignals": len(oos_sigs),
        "bayesianBucketsTrained": len(weights),
        "verdict": verdict,
        "verdictVi": verdict_vi,
        "verdictEn": verdict_en,
        "isSummary": {
            "baseline": compute_metrics(base_is_rs),
            "v2Adaptive": compute_metrics(v2_is_rs),
            "v3Adaptive": compute_metrics(v3_is_rs),
        },
        "oosSummary": {
            "baseline": oos_base_m,
            "v2Adaptive": oos_v2_m,
            "v3Adaptive": oos_v3_m,
        },
        "deltaV3VsV2R": delta_r,
        "byRegimeOos": by_regime_oos,
        "source": "Gate.io 1H Historical Futures",
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(
        f"[walkforward] Done: {len(selected)} symbols, {len(all_signals)} signals "
        f"(IS {len(is_sigs)} / OOS {len(oos_sigs)}), verdict={verdict}, "
        f"V3 OOS={oos_v3_m['winRatePct']}% WR / {oos_v3_m['netR']:+.2f}R (Δ vs V2.2: {delta_r:+.2f}R)"
    )
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--prev-url", default=DEFAULT_PREV_URL)
    ap.add_argument("--refresh-hours", type=float, default=6.0)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    out_path = Path(args.out_dir) / "squeeze-walkforward.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if not args.force and try_preserve_previous(args.prev_url, out_path, args.refresh_hours):
        return 0

    run_walkforward(out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
