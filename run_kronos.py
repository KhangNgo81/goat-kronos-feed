import argparse
import html as html_lib
import json
import os
import re
import sys
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import List

import httpx
import numpy as np
import pandas as pd

KRONOS_REPO_DIR = os.getenv("KRONOS_REPO_DIR", "/tmp/kronos_repo")
if KRONOS_REPO_DIR not in sys.path:
    sys.path.insert(0, KRONOS_REPO_DIR)

from model import Kronos, KronosPredictor, KronosTokenizer  # type: ignore

MODEL_ID = os.getenv("KRONOS_MODEL_ID", "NeoQuasar/Kronos-mini")
TOKENIZER_ID = os.getenv("KRONOS_TOKENIZER_ID", "NeoQuasar/Kronos-Tokenizer-2k")
MAX_CONTEXT = int(os.getenv("KRONOS_MAX_CONTEXT", "512"))
NUM_SAMPLES = int(os.getenv("KRONOS_SAMPLES", "12"))

# (okx_bar, gate_interval, kucoin_type, step_sec, horizon_steps, min_bars)
TF_SPECS = {
    "15m": ("15m", "15m", "15min", 900, 24, 50),
    "1h": ("1H", "1h", "1hour", 3600, 24, 50),
    "4h": ("4H", "4h", "4hour", 14400, 18, 50),
    "1d": ("1D", "1d", "1day", 86400, 14, 50),
    "1w": ("1W", "7d", "1week", 604800, 12, 30),
    "1M": ("1M", "30d", "1month", 2592000, 8, 18),
}

SYMBOLS = ("BTC", "ETH")


def _fetch_okx(symbol: str, bar: str, limit: int = 200, min_bars: int = 50) -> pd.DataFrame:
    inst_id = f"{symbol}-USDT"
    url = f"https://www.okx.com/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
    with httpx.Client(timeout=12.0, headers={"User-Agent": "GOAT-Forecast/1.0"}) as client:
        r = client.get(url)
        r.raise_for_status()
        payload = r.json()
    raw = payload.get("data") or []
    if len(raw) < min_bars:
        raise ValueError(f"OKX returned only {len(raw)} candles (need {min_bars})")

    rows = []
    for row in reversed(raw):
        ts_s = int(row[0]) // 1000
        o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
        vol = float(row[5])
        amt = float(row[7]) if len(row) > 7 else vol * c
        rows.append({"ts": ts_s, "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": amt})
    return pd.DataFrame(rows)


def _fetch_gate(symbol: str, interval: str, limit: int = 200, min_bars: int = 50) -> pd.DataFrame:
    pair = f"{symbol}_USDT"
    url = f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={pair}&interval={interval}&limit={limit}"
    with httpx.Client(timeout=12.0, headers={"User-Agent": "GOAT-Forecast/1.0"}) as client:
        r = client.get(url)
        r.raise_for_status()
        raw = r.json()
    if not isinstance(raw, list) or len(raw) < min_bars:
        raise ValueError("Gate.io returned insufficient candles")

    rows = []
    for row in raw:
        ts_s = int(row[0])
        amt = float(row[1])
        c, h, l, o = float(row[2]), float(row[3]), float(row[4]), float(row[5])
        vol = float(row[6]) if len(row) > 6 else (amt / c if c > 0 else 0.0)
        rows.append({"ts": ts_s, "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": amt})
    return pd.DataFrame(rows)


def _fetch_kucoin(symbol: str, kc_type: str, limit: int = 200, min_bars: int = 50) -> pd.DataFrame:
    url = f"https://api.kucoin.com/api/v1/market/candles?type={kc_type}&symbol={symbol}-USDT"
    with httpx.Client(timeout=12.0, headers={"User-Agent": "GOAT-Forecast/1.0"}) as client:
        r = client.get(url)
        r.raise_for_status()
        payload = r.json()
    raw = payload.get("data") or []
    if len(raw) < min_bars:
        raise ValueError("KuCoin returned insufficient candles")

    rows = []
    for row in reversed(raw[:limit]):
        ts_s = int(row[0])
        o, c, h, l = float(row[1]), float(row[2]), float(row[3]), float(row[4])
        vol, amt = float(row[5]), float(row[6])
        rows.append({"ts": ts_s, "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": amt})
    return pd.DataFrame(rows)


def fetch_candles(symbol: str, tf: str) -> pd.DataFrame:
    okx_bar, gate_iv, kc_type, _, _, min_bars = TF_SPECS[tf]
    errs = []
    for name, fn in (
        ("OKX", lambda: _fetch_okx(symbol, okx_bar, 200, min_bars)),
        ("Gate", lambda: _fetch_gate(symbol, gate_iv, 200, min_bars)),
        ("KuCoin", lambda: _fetch_kucoin(symbol, kc_type, 200, min_bars)),
    ):
        try:
            df = fn()
            df = df.drop_duplicates(subset=["ts"]).sort_values("ts").reset_index(drop=True)
            print(f"[{symbol} {tf}] Loaded {len(df)} candles from {name} (last close=${df['close'].iloc[-1]:.2f})", flush=True)
            return df
        except Exception as exc:
            errs.append(f"{name}: {exc}")
    raise RuntimeError(f"All candle feeds failed for {symbol} {tf}: " + " | ".join(errs))


def run_forecast(predictor: KronosPredictor, symbol: str, tf: str) -> dict:
    _, _, _, step_sec, horizon, _ = TF_SPECS[tf]
    df = fetch_candles(symbol, tf)

    x_df = df[["open", "high", "low", "close", "volume", "amount"]].reset_index(drop=True)
    x_ts = pd.Series(pd.to_datetime(df["ts"], unit="s", utc=True)).dt.tz_localize(None)
    last_ts = int(df["ts"].iloc[-1])
    future_unix = [last_ts + step_sec * (i + 1) for i in range(horizon)]
    y_ts = pd.Series(pd.to_datetime(future_unix, unit="s", utc=True)).dt.tz_localize(None)

    current_price = float(df["close"].iloc[-1])
    close_paths: List[List[float]] = []
    high_paths: List[List[float]] = []
    low_paths: List[List[float]] = []
    vol_paths: List[List[float]] = []

    pred_dfs = predictor.predict_batch(
        df_list=[x_df] * NUM_SAMPLES,
        x_timestamp_list=[x_ts] * NUM_SAMPLES,
        y_timestamp_list=[y_ts] * NUM_SAMPLES,
        pred_len=horizon,
        T=1.0,
        top_p=0.9,
        sample_count=1,
        verbose=False,
    )
    for pred_df in pred_dfs:
        closes = [float(v) for v in pred_df["close"].values[:horizon]]
        highs = [float(v) for v in pred_df["high"].values[:horizon]]
        lows = [float(v) for v in pred_df["low"].values[:horizon]]
        amts = [float(v) for v in pred_df["amount"].values[:horizon]] if "amount" in pred_df.columns else [0.0] * horizon
        if len(closes) == horizon and all(np.isfinite(c) and c > 0 for c in closes):
            close_paths.append(closes)
            high_paths.append([h if np.isfinite(h) and h > 0 else c for h, c in zip(highs, closes)])
            low_paths.append([l if np.isfinite(l) and l > 0 else c for l, c in zip(lows, closes)])
            vol_paths.append([max(0.0, a) if np.isfinite(a) else 0.0 for a in amts])

    if not close_paths:
        raise RuntimeError(f"Forecast model produced no valid paths for {symbol} {tf}")

    arr = np.array(close_paths, dtype=np.float64)
    arr_h = np.array(high_paths, dtype=np.float64)
    arr_l = np.array(low_paths, dtype=np.float64)
    arr_v = np.array(vol_paths, dtype=np.float64)

    medians = np.median(arr, axis=0)
    uppers = np.percentile(arr, 90, axis=0)
    lowers = np.percentile(arr, 10, axis=0)

    # Pick the Medoid real Kronos trajectory closest to consensus median (and matching majority direction)
    # so forecast candlesticks have authentic bull/bear bodies & natural waves instead of flattened dojis!
    norm_dists = np.mean(((arr - medians) / max(current_price, 1e-6)) ** 2, axis=1)
    consensus_up = float(np.mean(arr[:, -1] > current_price)) >= 0.5
    scores = []
    for idx in range(len(arr)):
        path_up = bool(arr[idx, -1] >= current_price)
        dir_penalty = 0.0 if path_up == consensus_up else 0.0005
        scores.append(float(norm_dists[idx]) + dir_penalty)
    best_idx = int(np.argmin(scores))

    # Recent average historical bar range for realistic wick proportioning
    hist_ranges = (df["high"].values[-min(24, len(df)):] - df["low"].values[-min(24, len(df)):])
    avg_hist_range = float(np.median(hist_ranges)) if len(hist_ranges) > 0 else current_price * 0.015

    rep_c = arr[best_idx]
    rep_h = arr_h[best_idx]
    rep_l = arr_l[best_idx]
    rep_v = arr_v[best_idx]

    forecast_candles = []
    prev_c = current_price
    for i in range(horizon):
        o = prev_c
        c = float(rep_c[i])
        body_hi = max(o, c)
        body_lo = min(o, c)
        body = body_hi - body_lo
        max_wick = max(body * 1.4, avg_hist_range * 0.9)
        hi = min(body_hi + max_wick, max(body_hi, float(rep_h[i])))
        lo = max(max(0.01, body_lo - max_wick), min(body_lo, float(rep_l[i])))
        forecast_candles.append(
            {
                "ts": future_unix[i],
                "o": round(o, 4),
                "h": round(hi, 4),
                "l": round(lo, 4),
                "c": round(c, 4),
                "v": round(float(rep_v[i]), 2),
            }
        )
        prev_c = c

    final_prices = arr[:, -1]
    upside_prob = float(np.mean(final_prices > current_price) * 100.0)

    hist_ret = np.diff(np.log(df["close"].values[-min(25, len(df)):]))
    hist_vol = float(np.std(hist_ret)) if len(hist_ret) > 2 else 0.01
    path_vols = [float(np.std(np.diff(np.log(np.concatenate([[current_price], p]))))) for p in arr]
    vol_amp_prob = float(np.mean([pv > hist_vol * 1.15 for pv in path_vols]) * 100.0)

    target_median = float(medians[-1])
    target_high = float(uppers[-1])
    target_low = float(lowers[-1])
    expected_return_pct = ((target_median - current_price) / current_price) * 100.0

    hist_bars = min(48, len(df))
    hist_slice = df.tail(hist_bars)
    history = [
        {
            "ts": int(r.ts),
            "o": round(float(r.open), 4),
            "h": round(float(r.high), 4),
            "l": round(float(r.low), 4),
            "c": round(float(r.close), 4),
            "v": round(float(r.amount), 2),
        }
        for r in hist_slice.itertuples(index=False)
    ]

    forecast_pts = [
        {
            "ts": future_unix[i],
            "median": round(float(medians[i]), 4),
            "upper": round(float(uppers[i]), 4),
            "lower": round(float(lowers[i]), 4),
        }
        for i in range(horizon)
    ]

    return {
        "symbol": symbol,
        "timeframe": tf,
        "source": "kronos_github",
        "modelLabel": MODEL_ID.split("/")[-1],
        "currentPrice": round(current_price, 4),
        "horizonSteps": horizon,
        "upsideProbPct": round(upside_prob, 1),
        "volAmpProbPct": round(vol_amp_prob, 1),
        "expectedReturnPct": round(expected_return_pct, 2),
        "targetMedian": round(target_median, 4),
        "targetHigh": round(target_high, 4),
        "targetLow": round(target_low, 4),
        "history": history,
        "forecast": forecast_pts,
        "forecastCandles": forecast_candles,
        "samplePaths": [[round(float(x), 4) for x in p] for p in close_paths[:6]],
        "updatedAt": int(time.time() * 1000),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", default="data")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print(f"Loading model={MODEL_ID} tokenizer={TOKENIZER_ID}...", flush=True)
    tokenizer = KronosTokenizer.from_pretrained(TOKENIZER_ID)
    model = Kronos.from_pretrained(MODEL_ID)
    predictor = KronosPredictor(model, tokenizer, device="cpu", max_context=MAX_CONTEXT)
    print(f"Model ready in {time.time() - t0:.1f}s", flush=True)

    succeeded = []
    failed = []
    for sym in SYMBOLS:
        for tf in TF_SPECS:
            try:
                t1 = time.time()
                result = run_forecast(predictor, sym, tf)
                out_path = out_dir / f"{sym.lower()}-{tf}.json"
                out_path.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
                succeeded.append(f"{sym}-{tf}")
                print(
                    f"[{sym} {tf}] Saved {out_path.name} in {time.time() - t1:.1f}s "
                    f"(upside={result['upsideProbPct']}%, target=${result['targetMedian']})",
                    flush=True,
                )
            except Exception as exc:
                failed.append(f"{sym}-{tf}: {exc}")
                print(f"[{sym} {tf}] ERROR: {exc}", flush=True)

    meta = {
        "ok": len(succeeded) > 0,
        "model": MODEL_ID,
        "tokenizer": TOKENIZER_ID,
        "samples": NUM_SAMPLES,
        "succeeded": succeeded,
        "failed": failed,
        "updatedAt": int(time.time() * 1000),
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Also harvest VIP KOL / Whale social headlines (Elon, Trump, CZ, Vitalik, Saylor, Hayes, Armstrong, Sun, Toly)
    try:
        vip_items = collect_vip_social_rss()
        (out_dir / "social-vip.json").write_text(
            json.dumps({"items": vip_items, "updatedAt": int(time.time() * 1000)}, separators=(",", ":")),
            encoding="utf-8",
        )
        print(f"[social-vip] Saved {len(vip_items)} VIP headlines", flush=True)
    except Exception as exc:
        print(f"[social-vip] non-fatal: {exc}", flush=True)

    # Also mirror Tree News live X (Twitter) wire so Cloudflare Worker gets real x.com posts with zero blocks
    try:
        with httpx.Client(timeout=12.0, headers={"User-Agent": "Mozilla/5.0 (compatible; GOAT-Hub/1.0)"}) as client:
            tr = client.get("https://news.treeofalpha.com/api/news?limit=30")
            if tr.status_code == 200:
                rows = tr.json()
                if isinstance(rows, list) and len(rows) > 0:
                    (out_dir / "tree-wire.json").write_text(
                        json.dumps(rows[:30], separators=(",", ":")),
                        encoding="utf-8",
                    )
                    print(f"[tree-wire] Saved {len(rows[:30])} live Tree News / X items", flush=True)
    except Exception as exc:
        print(f"[tree-wire] non-fatal: {exc}", flush=True)

    if not succeeded:
        raise SystemExit("All forecasts failed!")


def _clean_xml_text(raw: str) -> str:
    s = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1", raw)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def collect_vip_social_rss() -> List[dict]:
    queries = [
        '("Elon Musk" OR "Donald Trump" OR "Changpeng Zhao" OR "CZ" OR "Vitalik Buterin" OR "Michael Saylor") (crypto OR bitcoin OR dogecoin OR ethereum OR bnb)',
        '("Arthur Hayes" OR "Brian Armstrong" OR "Justin Sun" OR "Anatoly Yakovenko") (crypto OR bitcoin OR solana OR tron OR coinbase)',
    ]
    seen = set()
    items = []
    with httpx.Client(timeout=12.0, headers={"User-Agent": "Mozilla/5.0 (compatible; GOAT-Hub/1.0)"}) as client:
        for q in queries:
            try:
                r = client.get(
                    "https://news.google.com/rss/search",
                    params={"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"},
                )
                if r.status_code != 200:
                    continue
                for block in re.findall(r"<item[\s\S]*?</item>", r.text, flags=re.I)[:22]:
                    tm = re.search(r"<title[^>]*>([\s\S]*?)</title>", block, flags=re.I)
                    lm = re.search(r"<link[^>]*>([\s\S]*?)</link>", block, flags=re.I)
                    dm = re.search(r"<pubDate[^>]*>([\s\S]*?)</pubDate>", block, flags=re.I)
                    sm = re.search(r"<source[^>]*>([\s\S]*?)</source>", block, flags=re.I)
                    title = _clean_xml_text(tm.group(1)) if tm else ""
                    link = _clean_xml_text(lm.group(1)) if lm else ""
                    source = _clean_xml_text(sm.group(1)) if sm else "X / Social"
                    if not title or not link.startswith("http"):
                        continue
                    dash = title.rfind(" - ")
                    if dash > 25 and len(title) - dash < 42:
                        if not sm:
                            source = title[dash + 3 :].strip()
                        title = title[:dash].strip()
                    key = re.sub(r"[^a-z0-9]", "", title.lower())[:40]
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    pub_ms = int(time.time() * 1000)
                    if dm:
                        try:
                            pub_ms = int(parsedate_to_datetime(_clean_xml_text(dm.group(1))).timestamp() * 1000)
                        except Exception:
                            pass
                    items.append({"title": title, "link": link, "description": "", "pubDateMs": pub_ms, "source": source})
            except Exception:
                continue
    items.sort(key=lambda x: x["pubDateMs"], reverse=True)
    return items[:36]


if __name__ == "__main__":
    main()
