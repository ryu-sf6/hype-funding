#!/usr/bin/env python3
"""Market-wide snapshot for the daily crypto opportunity scan.

Runs in the same GitHub Actions job as collect.py. Public market data only:
no account, address, or key is used. Every source is optional; a failed
source is listed under "errors" and the rest is still written.

Writes:
  data/market_latest.json        full snapshot + screens (overwritten each run)
  data/market_history.csv        one compact row per run (kept ~400 days)
  data/market_fr_snapshots.csv   per-coin funding APR by venue for coins that
                                 matter (kept 14 days) to judge persistence

Screens (thresholds are defaults; raw numbers are kept so they can be re-cut):
  - carry candidates      Hyperliquid funding APR high now and over 7 days
  - negative funding      funding APR strongly negative
  - venue spreads         same coin, funding APR gap between HL / Binance / Bybit
  - HL spot vs perp       basis on coins that have a Hyperliquid spot market
  - Japan premium         domestic JPY price vs USD price x USD/JPY
  - stablecoins           deviation from 1.00
  - Deribit futures       annualized basis of dated futures
  - wrapped / staked      WBTC, cbBTC, stETH vs the underlying
"""
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

HL = "https://api.hyperliquid.xyz/info"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
LATEST_JSON = os.path.join(DATA_DIR, "market_latest.json")
HISTORY_CSV = os.path.join(DATA_DIR, "market_history.csv")
FR_SNAP_CSV = os.path.join(DATA_DIR, "market_fr_snapshots.csv")

HOUR_MS = 3600 * 1000
DAY_MS = 24 * HOUR_MS
YEAR_H = 24 * 365
UA = {"User-Agent": "Mozilla/5.0 (market-collect; public market data only)"}

TH = {
    "carry_apr_now": 0.20,        # funding APR now
    "carry_apr_7d": 0.15,         # funding APR, 7-day average
    "min_oi_usd": 20_000_000,     # Hyperliquid open interest
    "neg_apr": -0.20,             # strongly negative funding
    "core_neg_apr_7d": -0.10,     # BTC / ETH / SOL / HYPE negative on 7-day average
    "venue_spread_apr": 0.20,     # funding APR gap between venues
    "spot_perp_basis": 0.01,      # HL spot vs perp
    "jp_premium": 0.01,           # domestic JPY vs USD x USDJPY
    "stable_dev": 0.005,          # stablecoin deviation from 1.00
    "stable_min_circ_usd": 200_000_000,
    "deribit_basis_apr": 0.10,
    "wrapped_dev": 0.01,
}
CORE = ["BTC", "ETH", "SOL", "HYPE"]
VENUES = {"HlPerp": "hl", "BinPerp": "binance", "BybitPerp": "bybit"}
ERRORS = []


def now_ms():
    return int(time.time() * 1000)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http(url, payload=None, timeout=25, retries=2, raw=False):
    body = None if payload is None else json.dumps(payload).encode()
    headers = dict(UA)
    if body is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode("utf-8", "replace")
            return text if raw else json.loads(text)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


def safe(name, fn, default=None):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"{name}: {str(e)[:200]}")
        return default


def f(x):
    try:
        if x is None or x == "":
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def rnd(x, n=4):
    return None if x is None else round(x, n)


# ---------- Hyperliquid ----------

def hl_perps():
    meta, ctxs = http(HL, {"type": "metaAndAssetCtxs"})
    out = {}
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        mark, oracle = f(ctx.get("markPx")), f(ctx.get("oraclePx"))
        oi, fund = f(ctx.get("openInterest")), f(ctx.get("funding"))
        if mark is None or fund is None:
            continue
        out[asset["name"]] = {
            "funding_h": fund,
            "apr_now": fund * YEAR_H,
            "mark": mark,
            "oracle": oracle,
            "oi_usd": (oi or 0) * mark,
            "vol_usd": f(ctx.get("dayNtlVlm")) or 0,
        }
    return out


def hl_predicted():
    data = http(HL, {"type": "predictedFundings"})
    out = {}
    for item in data:
        coin, venues = item[0], item[1]
        row = {}
        for v in venues or []:
            name, info = v[0], v[1]
            key = VENUES.get(name)
            if key is None or not info:
                continue
            rate = f(info.get("fundingRate"))
            if rate is None:
                continue
            ih = f(info.get("fundingIntervalHours"))
            assumed = ih is None
            if assumed:
                ih = 1.0 if key == "hl" else 8.0
            row[key] = {"rate": rate, "interval_h": ih, "apr": rate * (24 / ih) * 365,
                        "interval_assumed": assumed}
        if row:
            out[coin] = row
    return out


def hl_spot():
    """Spot price by base token name, USDC-quoted pairs only."""
    meta, ctxs = http(HL, {"type": "spotMetaAndAssetCtxs"})
    token_name = {t["index"]: t["name"] for t in meta["tokens"]}
    ctx_by_coin = {c.get("coin"): c for c in ctxs if isinstance(c, dict)}
    out = {}
    for u in meta["universe"]:
        toks = u.get("tokens") or []
        if len(toks) != 2 or toks[1] != 0:
            continue
        ctx = ctx_by_coin.get(u.get("name"))
        if not ctx:
            continue
        px = f(ctx.get("midPx")) or f(ctx.get("markPx"))
        vol = f(ctx.get("dayNtlVlm")) or 0
        base = token_name.get(toks[0])
        if px is None or base is None:
            continue
        if base not in out or vol > out[base]["vol_usd"]:
            out[base] = {"px": px, "vol_usd": vol, "pair": u.get("name")}
    return out


def hl_funding_7d(coin, t_ms):
    data = http(HL, {"type": "fundingHistory", "coin": coin, "startTime": t_ms - 7 * DAY_MS})
    rates = [f(d.get("fundingRate")) for d in data]
    rates = [r for r in rates if r is not None]
    if not rates:
        return None
    return {"apr_7d": sum(rates) / len(rates) * YEAR_H, "hours": len(rates),
            "hours_negative": sum(1 for r in rates if r < 0)}


# ---------- FX ----------

def usdjpy():
    def yahoo():
        d = http("https://query1.finance.yahoo.com/v8/finance/chart/JPY=X?interval=1m&range=1d")
        m = d["chart"]["result"][0]["meta"]
        return {"rate": float(m["regularMarketPrice"]), "source": "yahoo",
                "time_utc": iso(int(m["regularMarketTime"]) * 1000)}

    def stooq():
        text = http("https://stooq.com/q/l/?s=usdjpy&f=sd2t2ohlcv&h&e=csv", raw=True)
        rows = list(csv.DictReader(text.strip().splitlines()))
        r = rows[0]
        return {"rate": float(r["Close"]), "source": "stooq",
                "time_utc": f"{r['Date']}T{r['Time']}Z (exchange local time may differ)"}

    def erapi():
        d = http("https://open.er-api.com/v6/latest/USD")
        return {"rate": float(d["rates"]["JPY"]), "source": "open.er-api (daily)",
                "time_utc": iso(int(d["time_last_update_unix"]) * 1000)}

    errs = []
    for fn in (yahoo, stooq, erapi):
        try:
            r = fn()
            if 50 < r["rate"] < 400:
                return r
            errs.append(f"{fn.__name__}: implausible {r['rate']}")
        except Exception as e:  # noqa: BLE001
            errs.append(f"{fn.__name__}: {str(e)[:120]}")
    raise RuntimeError("; ".join(errs))


# ---------- Japanese exchanges ----------

def jp_tickers():
    out = {}

    def bitbank(asset):
        d = http(f"https://public.bitbank.cc/{asset.lower()}_jpy/ticker")["data"]
        return {"bid": f(d["buy"]), "ask": f(d["sell"]), "time_utc": iso(int(d["timestamp"]))}

    def bitflyer(asset):
        d = http(f"https://api.bitflyer.com/v1/ticker?product_code={asset}_JPY")
        return {"bid": f(d["best_bid"]), "ask": f(d["best_ask"]), "time_utc": str(d.get("timestamp"))}

    def coincheck(asset):
        d = http(f"https://coincheck.com/api/ticker?pair={asset.lower()}_jpy")
        return {"bid": f(d["bid"]), "ask": f(d["ask"]), "time_utc": iso(int(d["timestamp"]) * 1000)}

    def gmo(asset):
        d = http(f"https://api.coin.z.com/public/v1/ticker?symbol={asset}")["data"][0]
        return {"bid": f(d["bid"]), "ask": f(d["ask"]), "time_utc": str(d.get("timestamp"))}

    plan = {
        "bitbank": (bitbank, ["BTC", "ETH", "XRP", "SOL"]),
        "bitflyer": (bitflyer, ["BTC", "ETH", "XRP"]),
        "coincheck": (coincheck, ["BTC", "ETH", "XRP"]),
        "gmo": (gmo, ["BTC", "ETH", "XRP", "SOL"]),
    }
    for ex, (fn, assets) in plan.items():
        for a in assets:
            t = safe(f"jp:{ex}:{a}", lambda fn=fn, a=a: fn(a))
            if t and t["bid"] and t["ask"]:
                out.setdefault(ex, {})[a] = t
    return out


# ---------- Stablecoins, Deribit, wrapped ----------

def stablecoins():
    d = http("https://stablecoins.llama.fi/stablecoins?includePrices=true", timeout=40)
    rows = []
    for a in d.get("peggedAssets", []):
        if a.get("pegType") != "peggedUSD":
            continue
        px = f(a.get("price"))
        circ = f((a.get("circulating") or {}).get("peggedUSD"))
        if px is None or circ is None or circ < TH["stable_min_circ_usd"]:
            continue
        rows.append({"symbol": a.get("symbol"), "name": a.get("name"), "price": px,
                     "dev": px - 1.0, "circ_usd": circ})
    rows.sort(key=lambda r: -r["circ_usd"])
    return rows


def deribit(currency, t_ms):
    d = http("https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
             f"?currency={currency}&kind=future")
    out = []
    for r in d.get("result", []):
        name = r.get("instrument_name", "")
        parts = name.split("-")
        if len(parts) != 2 or parts[1] == "PERPETUAL":
            continue
        try:
            exp = datetime.strptime(parts[1], "%d%b%y").replace(hour=8, tzinfo=timezone.utc)
        except ValueError:
            continue
        days = (exp.timestamp() * 1000 - t_ms) / DAY_MS
        mark = f(r.get("mark_price"))
        index = f(r.get("estimated_delivery_price")) or f(r.get("underlying_price"))
        if days < 3 or not mark or not index:
            continue
        basis = mark / index - 1
        out.append({"instrument": name, "days": round(days, 1), "mark": mark, "index": index,
                    "basis": basis, "basis_apr": basis * 365 / days,
                    "oi": f(r.get("open_interest")), "vol_usd": f(r.get("volume_usd"))})
    out.sort(key=lambda r: r["days"])
    return out


def wrapped():
    ids = {
        "BTC": "coingecko:bitcoin", "WBTC": "coingecko:wrapped-bitcoin",
        "cbBTC": "coingecko:coinbase-wrapped-btc",
        "ETH": "coingecko:ethereum", "stETH": "coingecko:staked-ether",
    }
    d = http("https://coins.llama.fi/prices/current/" + ",".join(ids.values()))["coins"]
    px = {k: f((d.get(v) or {}).get("price")) for k, v in ids.items()}
    out = []
    for tok, base in (("WBTC", "BTC"), ("cbBTC", "BTC"), ("stETH", "ETH")):
        if px.get(tok) and px.get(base):
            out.append({"token": tok, "vs": base, "ratio": px[tok] / px[base],
                        "dev": px[tok] / px[base] - 1})
    return out


# ---------- CSV helpers ----------

def append_trim(path, header, rows, keep_ms, t_ms):
    old = []
    if os.path.exists(path):
        with open(path, newline="") as fh:
            rd = csv.reader(fh)
            head = next(rd, None)
            if head == header:
                old = [r for r in rd if r and r[0].isdigit() and int(r[0]) >= t_ms - keep_ms]
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(old)
        w.writerows(rows)


def pct(x):
    return "" if x is None else f"{x:.6f}"


# ---------- main ----------

def main():
    t = now_ms()
    os.makedirs(DATA_DIR, exist_ok=True)

    perps = safe("hl:perps", hl_perps, {}) or {}
    pred = safe("hl:predictedFundings", hl_predicted, {}) or {}
    spot = safe("hl:spot", hl_spot, {}) or {}
    fx = safe("fx:usdjpy", usdjpy)
    jp = jp_tickers()
    stables = safe("stablecoins", stablecoins, []) or []
    drb = {c: (safe(f"deribit:{c}", lambda c=c: deribit(c, t), []) or []) for c in ("BTC", "ETH")}
    wr = safe("wrapped", wrapped, []) or []

    big = {c: p for c, p in perps.items() if p["oi_usd"] >= TH["min_oi_usd"]}

    # funding APR by venue (HL "now" comes from the live context, others are predicted)
    def venue_aprs(coin):
        row = {}
        if coin in perps:
            row["hl"] = perps[coin]["apr_now"]
        for key, v in (pred.get(coin) or {}).items():
            if key != "hl":
                row[key] = v["apr"]
        return row

    # 7-day funding for the coins that matter
    hot = sorted((c for c, p in big.items() if p["apr_now"] >= TH["carry_apr_now"]),
                 key=lambda c: -big[c]["apr_now"])[:12]
    cold = sorted((c for c, p in big.items() if p["apr_now"] <= TH["neg_apr"]),
                  key=lambda c: big[c]["apr_now"])[:8]
    need_7d = [c for c in dict.fromkeys(CORE + hot + cold) if c in perps]
    hist7 = {}
    for c in need_7d:
        r = safe(f"hl:fundingHistory:{c}", lambda c=c: hl_funding_7d(c, t))
        if r:
            hist7[c] = r

    # spot <-> perp name match on Hyperliquid
    def spot_for(coin):
        for name in (coin, "U" + coin):
            s = spot.get(name)
            if s and s["vol_usd"] >= 100_000 and perps[coin]["mark"]:
                ratio = perps[coin]["mark"] / s["px"]
                if 0.8 < ratio < 1.25:   # unrelated tokens that share a ticker fall outside
                    return name, s, ratio - 1
        return None

    def describe(coin):
        p = perps[coin]
        row = {"coin": coin, "hl_apr_now": rnd(p["apr_now"]), "oi_usd": round(p["oi_usd"]),
               "vol_usd_24h": round(p["vol_usd"]), "mark": p["mark"]}
        h = hist7.get(coin)
        if h:
            row.update({"hl_apr_7d": rnd(h["apr_7d"]), "hours_7d": h["hours"],
                        "hours_negative_7d": h["hours_negative"]})
        for k, v in venue_aprs(coin).items():
            if k != "hl":
                row[f"{k}_apr_pred"] = rnd(v)
        sp = spot_for(coin)
        row["hl_spot"] = None if not sp else {"token": sp[0], "px": sp[1]["px"],
                                              "vol_usd_24h": round(sp[1]["vol_usd"]),
                                              "perp_vs_spot": rnd(sp[2], 5)}
        return row

    core = {c: describe(c) for c in CORE if c in perps}

    carry = []
    for c in hot:
        d = describe(c)
        d["meets_7d"] = d.get("hl_apr_7d") is not None and d["hl_apr_7d"] >= TH["carry_apr_7d"]
        carry.append(d)

    negative = [describe(c) for c in cold]
    core_negative = [c for c, d in core.items()
                     if d.get("hl_apr_7d") is not None and d["hl_apr_7d"] <= TH["core_neg_apr_7d"]]

    spreads = []
    for c in big:
        a = venue_aprs(c)
        if len(a) < 2:
            continue
        hi, lo = max(a, key=a.get), min(a, key=a.get)
        gap = a[hi] - a[lo]
        if gap >= TH["venue_spread_apr"]:
            detail = {k: {"rate": v["rate"], "interval_h": v["interval_h"],
                          "interval_assumed": v["interval_assumed"]}
                      for k, v in (pred.get(c) or {}).items() if k != "hl"}
            spreads.append({"coin": c, "spread_apr": rnd(gap), "receive_short_on": hi,
                            "pay_long_on": lo, "aprs": {k: rnd(v) for k, v in a.items()},
                            "predicted_detail": detail,
                            "oi_usd": round(big[c]["oi_usd"])})
    spreads.sort(key=lambda r: -r["spread_apr"])
    spreads = spreads[:15]

    high_other = []
    for c in big:
        for k, v in venue_aprs(c).items():
            if k != "hl" and v >= TH["carry_apr_now"]:
                high_other.append({"coin": c, "venue": k, "apr_pred": rnd(v),
                                   "hl_apr_now": rnd(big[c]["apr_now"])})
    high_other.sort(key=lambda r: -r["apr_pred"])
    high_other = high_other[:15]

    basis = []
    for c in perps:
        sp = spot_for(c)
        if sp:
            basis.append({"coin": c, "spot_token": sp[0], "perp_vs_spot": rnd(sp[2], 5),
                          "spot_vol_usd_24h": round(sp[1]["vol_usd"]),
                          "hl_apr_now": rnd(perps[c]["apr_now"])})
    basis.sort(key=lambda r: -abs(r["perp_vs_spot"]))
    basis_flag = [b for b in basis if abs(b["perp_vs_spot"]) >= TH["spot_perp_basis"]]

    jp_rows = []
    if fx:
        for ex, assets in jp.items():
            for a, tk in assets.items():
                usd = (perps.get(a) or {}).get("oracle") or (perps.get(a) or {}).get("mark")
                if not usd:
                    continue
                fair = usd * fx["rate"]
                mid = (tk["bid"] + tk["ask"]) / 2
                jp_rows.append({
                    "exchange": ex, "asset": a, "bid_jpy": tk["bid"], "ask_jpy": tk["ask"],
                    "usd_ref": usd, "fair_jpy": round(fair),
                    "premium_mid": rnd(mid / fair - 1, 5),
                    "sell_in_japan": rnd(tk["bid"] / fair - 1, 5),   # >0: Japan is rich
                    "buy_in_japan": rnd(tk["ask"] / fair - 1, 5),    # <0: Japan is cheap
                    "ticker_time": tk["time_utc"],
                })
    jp_rows.sort(key=lambda r: -abs(r["premium_mid"]))
    jp_flag = [r for r in jp_rows if r["sell_in_japan"] >= TH["jp_premium"]
               or r["buy_in_japan"] <= -TH["jp_premium"]]

    stable_flag = [{"symbol": s["symbol"], "price": rnd(s["price"], 5), "dev": rnd(s["dev"], 5),
                    "circ_usd": round(s["circ_usd"])}
                   for s in stables if abs(s["dev"]) >= TH["stable_dev"]]
    stable_major = [{"symbol": s["symbol"], "price": rnd(s["price"], 5),
                     "circ_usd": round(s["circ_usd"])} for s in stables[:12]]

    drb_rows = []
    for cur, rows in drb.items():
        for r in rows:
            drb_rows.append({"instrument": r["instrument"], "days": r["days"],
                             "basis": rnd(r["basis"], 5), "basis_apr": rnd(r["basis_apr"]),
                             "oi": r["oi"], "vol_usd_24h": r["vol_usd"]})
    drb_flag = [r for r in drb_rows if r["basis_apr"] >= TH["deribit_basis_apr"]]

    wr_rows = [{"token": w["token"], "vs": w["vs"], "dev": rnd(w["dev"], 5)} for w in wr]
    wr_flag = [w for w in wr_rows if abs(w["dev"]) >= TH["wrapped_dev"]]

    flags = []
    ok7 = [c["coin"] for c in carry if c["meets_7d"]]
    if ok7:
        flags.append("carry: " + ", ".join(ok7))
    if core_negative:
        flags.append("core negative funding (7d): " + ", ".join(core_negative))
    if spreads:
        flags.append("venue spread: " + ", ".join(s["coin"] for s in spreads[:5]))
    if basis_flag:
        flags.append("HL spot/perp basis: " + ", ".join(b["coin"] for b in basis_flag[:5]))
    if jp_flag:
        flags.append("Japan premium: " + ", ".join(f"{r['exchange']} {r['asset']}" for r in jp_flag[:5]))
    if stable_flag:
        flags.append("stablecoin deviation: " + ", ".join(s["symbol"] for s in stable_flag[:5]))
    if drb_flag:
        flags.append("Deribit basis: " + ", ".join(r["instrument"] for r in drb_flag[:5]))
    if wr_flag:
        flags.append("wrapped deviation: " + ", ".join(w["token"] for w in wr_flag))

    snapshot = {
        "generated_utc": iso(t),
        "thresholds": TH,
        "flags": flags,
        "fx_usdjpy": fx,
        "core": core,
        "carry_candidates": carry,
        "negative_funding": negative,
        "venue_spreads": spreads,
        "high_funding_other_venues": high_other,
        "hl_spot_perp_basis": {"flagged": basis_flag, "largest": basis[:10]},
        "japan_premium": {"flagged": jp_flag, "all": jp_rows},
        "stablecoins": {"flagged": stable_flag, "largest": stable_major},
        "deribit_futures": {"flagged": drb_flag, "all": drb_rows},
        "wrapped": {"flagged": wr_flag, "all": wr_rows},
        "coverage": {"hl_perps": len(perps), "hl_perps_oi_over_min": len(big),
                     "predicted_funding_coins": len(pred), "hl_spot_tokens": len(spot),
                     "jp_exchanges": sorted(jp), "stablecoins_over_min": len(stables)},
        "errors": ERRORS,
        "note": ("APR = funding rate annualized, as a fraction (0.20 = 20%/yr). hl_apr_now is the "
                 "live hourly rate x 24 x 365; *_apr_pred is the venue's predicted next funding, "
                 "annualized with its interval (interval_assumed coins use 8h). Positive funding: "
                 "longs pay shorts. perp_vs_spot > 0: perp is above spot. japan_premium compares "
                 "the domestic JPY quote with Hyperliquid's USD oracle price x USD/JPY; on weekends "
                 "USD/JPY is the Friday close. Flags apply the default thresholds mechanically and "
                 "ignore fees, spreads, transfer time and limits."),
    }
    with open(LATEST_JSON, "w") as fh:
        json.dump(snapshot, fh, indent=1, ensure_ascii=False)

    # compact history row
    def core_v(c, k):
        return (core.get(c) or {}).get(k)

    def jp_btc(ex):
        for r in jp_rows:
            if r["exchange"] == ex and r["asset"] == "BTC":
                return r["premium_mid"]
        return None

    drb_btc = [r["basis_apr"] for r in drb_rows if r["instrument"].startswith("BTC-")]
    top_carry = carry[0] if carry else None
    top_spread = spreads[0] if spreads else None
    worst_stable = max(stables, key=lambda s: abs(s["dev"])) if stables else None
    header = ["time_ms", "time_utc", "usdjpy", "fx_source", "btc_usd",
              "btc_hl_apr", "btc_hl_apr_7d", "btc_binance_apr", "btc_bybit_apr",
              "eth_hl_apr", "sol_hl_apr", "hype_hl_apr",
              "jp_btc_bitbank", "jp_btc_bitflyer", "jp_btc_coincheck", "jp_btc_gmo",
              "deribit_btc_max_basis_apr", "n_carry_7d", "top_carry_coin", "top_carry_apr",
              "top_spread_coin", "top_spread_apr", "worst_stable", "worst_stable_dev", "n_errors"]
    row = [t, iso(t), "" if not fx else fx["rate"], "" if not fx else fx["source"],
           (perps.get("BTC") or {}).get("oracle", ""),
           pct(core_v("BTC", "hl_apr_now")), pct(core_v("BTC", "hl_apr_7d")),
           pct(core_v("BTC", "binance_apr_pred")), pct(core_v("BTC", "bybit_apr_pred")),
           pct(core_v("ETH", "hl_apr_now")), pct(core_v("SOL", "hl_apr_now")),
           pct(core_v("HYPE", "hl_apr_now")),
           pct(jp_btc("bitbank")), pct(jp_btc("bitflyer")), pct(jp_btc("coincheck")),
           pct(jp_btc("gmo")),
           pct(max(drb_btc) if drb_btc else None), len(ok7),
           "" if not top_carry else top_carry["coin"],
           pct(None if not top_carry else top_carry["hl_apr_now"]),
           "" if not top_spread else top_spread["coin"],
           pct(None if not top_spread else top_spread["spread_apr"]),
           "" if not worst_stable else worst_stable["symbol"],
           pct(None if not worst_stable else worst_stable["dev"]), len(ERRORS)]
    append_trim(HISTORY_CSV, header, [row], 400 * DAY_MS, t)

    # per-coin funding by venue, for coins that matter
    watch = set(CORE) | set(hot) | set(cold) | {s["coin"] for s in spreads} \
        | {h["coin"] for h in high_other}
    fr_rows = []
    for c in sorted(watch):
        if c not in perps:
            continue
        a = venue_aprs(c)
        fr_rows.append([t, iso(t), c, pct(a.get("hl")), pct(a.get("binance")), pct(a.get("bybit")),
                        round(perps[c]["oi_usd"])])
    append_trim(FR_SNAP_CSV, ["time_ms", "time_utc", "coin", "hl_apr", "binance_apr", "bybit_apr",
                              "hl_oi_usd"], fr_rows, 14 * DAY_MS, t)

    print("market snapshot:", json.dumps({"flags": flags, "coverage": snapshot["coverage"],
                                          "errors": ERRORS}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print("ERROR:", e, file=sys.stderr)
        sys.exit(1)
