#!/usr/bin/env python3
"""Spot and volatility inputs for the bracket pricer, from free keyless sources.

  crypto spot     Coinbase Exchange ticker (BTC-USD, ETH-USD). Kalshi settles
                  KXBTC/KXETH on the CF Benchmarks real-time index (BRTI/ERTI),
                  a multi-exchange composite; Coinbase is a close proxy, not the
                  settlement source.
  crypto implied  Deribit DVOL (BTC, ETH): 30-day implied vol, annualized on
                  365 days, in percent. GET /public/get_volatility_index_data.
  crypto realized Coinbase hourly candles -> stdev of log returns x sqrt(24 x 365).
                  Coinbase candle rows are [time, low, high, open, close, volume].
  index implied   Cboe daily history CSVs: VIX (S&P 500, for KXINX) and VXN
                  (Nasdaq-100, for KXNASDAQ100). Daily closes only; the latest
                  row is the previous session. Columns DATE,OPEN,HIGH,LOW,CLOSE.
  index spot      no free real-time feed is used here: pass --spot to the pricer
                  from your broker or data vendor.

Usage:
    python vol_inputs.py --demo
    python vol_inputs.py --asset BTC
    python vol_inputs.py --asset SPX
    python vol_inputs.py --asset ETH --realized-hours 336

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import statistics
import time
import urllib.request
from datetime import datetime, timezone
from typing import Optional

UA = {"User-Agent": "kalshi-bracket-pricer/1.0", "Accept": "application/json"}
COINBASE = "https://api.exchange.coinbase.com"
DERIBIT = "https://www.deribit.com/api/v2/public"
CBOE = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{}_History.csv"

CBOE_INDEX = {"SPX": "VIX", "NDX": "VXN"}          # underlying -> implied vol index
SERIES_ASSET = {"KXBTC": "BTC", "KXETH": "ETH", "KXINX": "SPX", "KXNASDAQ100": "NDX"}


def _get(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:    # follows redirects
        return r.read()


# ── parsers (pure, tested offline) ──────────────────────────────────
def realized_vol_from_candles(rows: list[list], periods_per_year: float) -> tuple[float, int]:
    """rows: Coinbase candles [time, low, high, open, close, volume] in any order.
    Returns (annualized vol, number of returns)."""
    rows = sorted(rows, key=lambda r: r[0])
    closes = [float(r[4]) for r in rows]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        raise ValueError("need at least 3 candles")
    return statistics.stdev(rets) * math.sqrt(periods_per_year), len(rets)


def parse_dvol(resp: dict) -> tuple[float, datetime]:
    """Deribit DVOL response -> (annualized vol as a fraction, time of the last close)."""
    data = resp["result"]["data"]
    if not data:
        raise ValueError("no DVOL data in range")
    ts, _o, _h, _l, close = max(data, key=lambda r: r[0])
    return close / 100.0, datetime.fromtimestamp(ts / 1000, tz=timezone.utc)


def parse_cboe_csv(text: str) -> tuple[float, str]:
    """Cboe history CSV -> (latest close as a fraction, its date as YYYY-MM-DD)."""
    rows = [r for r in csv.DictReader(io.StringIO(text)) if r.get("CLOSE")]
    if not rows:
        raise ValueError("empty Cboe CSV")
    last = max(rows, key=lambda r: datetime.strptime(r["DATE"], "%m/%d/%Y"))
    return float(last["CLOSE"]) / 100.0, datetime.strptime(last["DATE"], "%m/%d/%Y").strftime("%Y-%m-%d")


def cboe_history(text: str) -> dict[str, float]:
    """All closes, {YYYY-MM-DD: vol fraction}, for calibration."""
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("CLOSE"):
            out[datetime.strptime(r["DATE"], "%m/%d/%Y").strftime("%Y-%m-%d")] = float(r["CLOSE"]) / 100
    return out


# ── fetchers ────────────────────────────────────────────────────────
def coinbase_spot(product: str) -> float:
    return float(json.loads(_get(f"{COINBASE}/products/{product}/ticker"))["price"])


def coinbase_candles(product: str, granularity: int = 3600, start: Optional[int] = None,
                     end: Optional[int] = None) -> list[list]:
    """At most 300 candles per request (Coinbase limit)."""
    url = f"{COINBASE}/products/{product}/candles?granularity={granularity}"
    if start is not None and end is not None:
        iso = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        url += f"&start={iso(start)}&end={iso(end)}"
    return json.loads(_get(url))


def coinbase_realized_vol(product: str, hours: int = 168) -> tuple[float, int]:
    if hours > 299:
        rows, end = [], int(time.time())
        while len(rows) < hours + 1:
            chunk = coinbase_candles(product, 3600, end - 300 * 3600, end)
            if not chunk:
                break
            rows += chunk
            end = min(r[0] for r in chunk)
            time.sleep(0.2)
        rows = sorted({r[0]: r for r in rows}.values(), key=lambda r: r[0])[-(hours + 1):]
    else:
        rows = sorted(coinbase_candles(product), key=lambda r: r[0])[-(hours + 1):]
    return realized_vol_from_candles(rows, 24 * 365)


def deribit_dvol(currency: str, at: Optional[float] = None) -> tuple[float, datetime]:
    end = int((at or time.time()) * 1000)
    url = (f"{DERIBIT}/get_volatility_index_data?currency={currency}"
           f"&start_timestamp={end - 6 * 3600 * 1000}&end_timestamp={end}&resolution=3600")
    return parse_dvol(json.loads(_get(url)))


def cboe_vol(index: str) -> tuple[float, str]:
    return parse_cboe_csv(_get(CBOE.format(index)).decode())


def inputs_for(asset: str, realized_hours: int = 168) -> dict:
    asset = asset.upper()
    if asset in ("BTC", "ETH"):
        product = f"{asset}-USD"
        dvol, dvol_t = deribit_dvol(asset)
        rv, n = coinbase_realized_vol(product, realized_hours)
        return {"asset": asset, "basis": "crypto", "spot": coinbase_spot(product),
                "spot_source": f"Coinbase {product} (proxy for CF Benchmarks RTI)",
                "implied_vol": dvol, "implied_source": f"Deribit DVOL {asset} at {dvol_t:%Y-%m-%d %H:%MZ}",
                "realized_vol": rv, "realized_source": f"Coinbase hourly, {n} returns"}
    if asset in CBOE_INDEX:
        idx = CBOE_INDEX[asset]
        v, d = cboe_vol(idx)
        return {"asset": asset, "basis": "equity", "spot": None,
                "spot_source": "pass --spot (no free real-time index feed)",
                "implied_vol": v, "implied_source": f"Cboe {idx} close {d}",
                "realized_vol": None, "realized_source": None}
    raise ValueError("asset must be BTC, ETH, SPX or NDX")


def main() -> None:
    p = argparse.ArgumentParser(description="Spot and vol inputs (keyless)")
    p.add_argument("--asset", choices=["BTC", "ETH", "SPX", "NDX"])
    p.add_argument("--realized-hours", type=int, default=168)
    p.add_argument("--demo", action="store_true", help="parse canned responses offline")
    args = p.parse_args()
    if args.demo:
        candles = [[1797811200 + 3600 * i, 0, 0, 0, 45000 * math.exp(0.004 * (-1) ** i), 1]
                   for i in range(25)]
        rv, n = realized_vol_from_candles(candles, 24 * 365)
        print(f"realized vol from 25 alternating +-0.4% hourly closes: {rv:.4f} ({n} returns)")
        dv = {"result": {"data": [[1797814800000, 70.24, 70.4, 69.56, 69.62],
                                  [1797822000000, 69.82, 70.17, 69.74, 69.99]]}}
        print("DVOL parse:", parse_dvol(dv))
        print("Cboe parse:", parse_cboe_csv("DATE,OPEN,HIGH,LOW,CLOSE\n"
                                            "12/17/2026,22.76,22.76,20.05,20.38\n"
                                            "12/18/2026,21.19,21.19,17.15,17.39\n"))
        return
    if not args.asset:
        p.error("--asset is required (or --demo)")
    print(json.dumps(inputs_for(args.asset, args.realized_hours), indent=2, default=str))


if __name__ == "__main__":
    main()
