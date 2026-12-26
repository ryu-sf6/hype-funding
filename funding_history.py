#!/usr/bin/env python3
"""Backfill and keep hourly funding history for HIP-3 stock / index perps.

For the weekly research task (hypothesis H002: hold the stock or ETF, short the
perp, collect funding). Reads the coin list from data/equity_perp_snapshots.csv
(written by market_collect.py) and saves about 6 months of hourly funding per coin.

  data/funding_history/<dex>_<TICKER>.csv   time_ms,time_utc,funding_rate,premium
  data/funding_history_status.json          rows / first / last / error per coin

Market data only, from the public info endpoint. No account, address, or key is used.
"""
import csv
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

API = "https://api.hyperliquid.xyz/info"
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
SNAP_CSV = os.path.join(DATA_DIR, "equity_perp_snapshots.csv")
OUT_DIR = os.path.join(DATA_DIR, "funding_history")
STATUS_JSON = os.path.join(DATA_DIR, "funding_history_status.json")

HOUR_MS = 3600 * 1000
DAY_MS = 24 * HOUR_MS
BACKFILL_MS = 190 * DAY_MS     # a little more than 6 months on the first run
KEEP_MS = 400 * DAY_MS         # keep roughly 400 days
MIN_OI_USD = 5_000_000         # coins whose open interest ever reached this in the snapshots
KINDS = ("stock", "index")
ALWAYS = ("xyz:TLT",)          # always collected, whatever its open interest
PAGE = 500                     # fundingHistory returns at most 500 rows per call
GAP_S = 2.5                    # spacing between calls: a full page weighs about 45 (20 + 1 per 20 rows),
                               # and the API allows 1200 weight per minute


def post(payload, retries=4):
    body = json.dumps(payload).encode()
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{payload.get('type')} {payload.get('coin')}: {last_err}")


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def coin_list():
    max_oi, kind = {}, {}
    if os.path.exists(SNAP_CSV):
        with open(SNAP_CSV, newline="") as f:
            for r in csv.DictReader(f):
                try:
                    oi = float(r.get("oi_usd") or 0)
                except ValueError:
                    continue
                c = r.get("coin") or ""
                if ":" not in c:
                    continue
                max_oi[c] = max(max_oi.get(c, 0.0), oi)
                kind[c] = r.get("kind")
    coins = {c for c, oi in max_oi.items() if oi >= MIN_OI_USD and kind.get(c) in KINDS}
    coins.update(ALWAYS)
    return sorted(coins)


def path_for(coin):
    return os.path.join(OUT_DIR, coin.replace(":", "_").replace("/", "_") + ".csv")


def load(path):
    rows = {}
    if os.path.exists(path):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                rows[int(r["time_ms"])] = (r["funding_rate"], r.get("premium") or "")
    return rows


def save(path, rows, now_ms):
    cutoff = now_ms - KEEP_MS
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_ms", "time_utc", "funding_rate", "premium"])
        for t in sorted(rows):
            if t >= cutoff:
                w.writerow([t, iso(t), rows[t][0], rows[t][1]])
    os.replace(tmp, path)


def fetch(coin, start_ms, now_ms):
    out, start, calls = {}, start_ms, 0
    while start < now_ms:
        data = post({"type": "fundingHistory", "coin": coin, "startTime": start})
        calls += 1
        time.sleep(GAP_S)
        if not data:
            break
        for it in data:
            prem = it.get("premium")
            out[int(it["time"])] = (f"{float(it['fundingRate']):.10f}",
                                    "" if prem is None else f"{float(prem):.10f}")
        last = max(int(it["time"]) for it in data)
        if len(data) < PAGE or last + 1 <= start:
            break
        start = last + 1
    return out, calls


def main():
    now_ms = int(time.time() * 1000)
    os.makedirs(OUT_DIR, exist_ok=True)
    status = {"generated_utc": iso(now_ms), "min_oi_usd": MIN_OI_USD, "kinds": list(KINDS),
              "note": ("Hourly funding_rate as a fraction (0.0000125 = 0.00125%/h). Coins = stock/index "
                       "perps whose open interest reached min_oi_usd at least once in "
                       "equity_perp_snapshots.csv, plus xyz:TLT. Open interest history is not stored."),
              "coins": {}}
    total_calls = 0
    for coin in coin_list():
        path = path_for(coin)
        rows = load(path)
        start = (max(rows) + 1) if rows else now_ms - BACKFILL_MS
        start = max(start, now_ms - BACKFILL_MS)
        info = {"file": os.path.relpath(path, BASE)}
        try:
            new, calls = fetch(coin, start, now_ms)
            total_calls += calls
            rows.update(new)
            info["added"] = len(new)
        except Exception as e:  # noqa: BLE001  keep going with the other coins
            info["error"] = str(e)[:300]
        if rows:
            save(path, rows, now_ms)
            kept = [t for t in rows if t >= now_ms - KEEP_MS]
            info.update(rows=len(kept), first_utc=iso(min(kept)), last_utc=iso(max(kept)))
        status["coins"][coin] = info
    status["api_calls"] = total_calls
    status["errors"] = sorted(c for c, i in status["coins"].items() if "error" in i)
    with open(STATUS_JSON, "w") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
    print(f"coins={len(status['coins'])} calls={total_calls} errors={len(status['errors'])}")


if __name__ == "__main__":
    main()
