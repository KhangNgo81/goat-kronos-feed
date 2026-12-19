import argparse
import json
import os
import sys
import time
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

# (okx_bar, gate_interval, kucoin_type, step_sec, horizon_steps)
TF_SPECS = {
    "15m": ("15m", "15m", "15min", 900, 24),
    "1h": ("1H", "1h", "1hour", 3600, 24),
    "4h": ("4H", "4h", "4hour", 14400, 18),
}

SYMBOLS = ("BTC", "ETH")


def _fetch_okx(symbol: str, bar: str, limit: int = 200) -> pd.DataFrame:
    inst_id = f"{symbol}-USDT"
    url = f"https://www.okx.com/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
    with httpx.Client(timeout=12.0, headers={"User-Agent": "GOAT-Kronos/1.0"}) as client:
        r = client.get(url)
        r.raise_for_status()
        payload = r.json()
    raw = payload.get("data") or []
    if len(raw) < 50:
        raise ValueError(f"OKX returned only {len(raw)} candles")

    rows = []
    for row in reversed(raw):
        ts_s = int(row[0]) // 1000
        o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
        vol = float(row[5])
        amt = float(row[7]) if len(row) > 7 else vol * c
        rows.append({"ts": ts_s, "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": amt})
    return pd.DataFrame(rows)


def _fetch_gate(symbol: str, interval: str, limit: int = 200) -> pd.DataFrame:
    pair = f"{symbol}_USDT"
    url = f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={pair}&interval={interval}&limit={limit}"
    with httpx.Client(timeout=12.0, headers={"User-Agent": "GOAT-Kronos/1.0"}) as client:
        r = client.get(url)
        r.raise_for_status()
        raw = r.json()
    if not isinstance(raw, list) or len(raw) < 50:
        raise ValueError("Gate.io returned insufficient candles")

    rows = []
    for row in raw:
        # Gate: [ts_sec, quote_vol, close, high, low, open, base_vol]
        ts_s = int(row[0])
        amt = float(row[1])
        c, h, l, o = float(row[2]), float(row[3]), float(row[4]), float(row[5])
        vol = float(row[6]) if len(row) > 6 else (amt / c if c > 0 else 0.0)
        rows.append({"ts": ts_s, "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": amt})
    return pd.DataFrame(rows)


def _fetch_kucoin(symbol: str, kc_type: str, limit: int = 200) -> pd.DataFrame:
    url = f"https://api.kucoin.com/api/v1/market/candles?type={kc_type}&symbol={symbol}-USDT"
    with httpx.Client(timeout=12.0, headers={"User-Agent": "GOAT-Kronos/1.0"}) as client:
        r = client.get(url)
        r.raise_for_status()
        payload = r.json()
    raw = payload.get("data") or []
    if len(raw) < 50:
        raise ValueError("KuCoin returned insufficient candles")

    rows = []
    for row in reversed(raw[:limit]):
        # KuCoin: [ts_sec, open, close, high, low, volume, turnover]
        ts_s = int(row[0])
        o, c, h, l = float(row[1]), float(row[2]), float(row[3]), float(row[4])
        vol, amt = float(row[5]), float(row[6])
        rows.append({"ts": ts_s, "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": amt})
    return pd.DataFrame(rows)


def fetch_candles(symbol: str, tf: str) -> pd.DataFrame:
    okx_bar, gate_iv, kc_type, _, _ = TF_SPECS[tf]
    errs = []
    for name, fn in (
        ("OKX", lambda: _fetch_okx(symbol, okx_bar)),
        ("Gate", lambda: _fetch_gate(symbol, gate_iv)),
        ("KuCoin", lambda: _fetch_kucoin(symbol, kc_type)),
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
    _, _, _, step_sec, horizon = TF_SPECS[tf]
    df = fetch_candles(symbol, tf)

    x_df = df[["open", "high", "low", "close", "volume", "amount"]].reset_index(drop=True)
    x_ts = pd.Series(pd.to_datetime(df["ts"], unit="s", utc=True)).dt.tz_localize(None)
    last_ts = int(df["ts"].iloc[-1])
    future_unix = [last_ts + step_sec * (i + 1) for i in range(horizon)]
    y_ts = pd.Series(pd.to_datetime(future_unix, unit="s", utc=True)).dt.tz_localize(None)

    current_price = float(df["close"].iloc[-1])
    paths: List[List[float]] = []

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
        if len(closes) == horizon and all(np.isfinite(c) and c > 0 for c in closes):
            paths.append(closes)

    if not paths:
        raise RuntimeError(f"Kronos produced no valid paths for {symbol} {tf}")

    arr = np.array(paths, dtype=np.float64)
    medians = np.median(arr, axis=0)
    uppers = np.percentile(arr, 90, axis=0)
    lowers = np.percentile(arr, 10, axis=0)

    final_prices = arr[:, -1]
    upside_prob = float(np.mean(final_prices > current_price) * 100.0)

    hist_ret = np.diff(np.log(df["close"].values[-25:]))
    hist_vol = float(np.std(hist_ret)) if len(hist_ret) > 2 else 0.01
    path_vols = [float(np.std(np.diff(np.log(np.concatenate([[current_price], p]))))) for p in arr]
    vol_amp_prob = float(np.mean([pv > hist_vol * 1.15 for pv in path_vols]) * 100.0)

    target_median = float(medians[-1])
    target_high = float(uppers[-1])
    target_low = float(lowers[-1])
    expected_return_pct = ((target_median - current_price) / current_price) * 100.0

    hist_slice = df.tail(48)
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
        "samplePaths": [[round(float(x), 4) for x in p] for p in paths[:6]],
        "updatedAt": int(time.time() * 1000),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", default="data")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print(f"Loading official Kronos tokenizer={TOKENIZER_ID} model={MODEL_ID}...", flush=True)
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

    if not succeeded:
        raise SystemExit("All forecasts failed!")


if __name__ == "__main__":
    main()
