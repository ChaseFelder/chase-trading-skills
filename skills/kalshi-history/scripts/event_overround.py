#!/usr/bin/env python3
"""Overround of Kalshi range events over time (history) or right now (live).

For an event whose brackets partition the outcome (exactly one YES), fair
prices sum to $1.00. The excess is the overround. Three sums, per instant:

  sum_ask   cost to buy YES on every bracket (what a taker pays)   >= 1 usually
  sum_bid   proceeds from selling YES on every bracket              <= 1 usually
  sum_mid   midpoints; the usual "overround" figure

plus `longshot_mid`, the midpoint mass sitting in brackets priced <= $0.20,
which is where the favorite-longshot bias says the overpricing lives.

History uses stored candles with an AS-OF join: at instant T each bracket
contributes its latest candle with end_ts <= T (never a candle that contains
T). Brackets with no YES bid (common in the cheap tails) are counted in
`n_no_bid` and contribute 0; brackets with no ask are counted in `n_no_ask`
and contribute 1 (that is what Kalshi reports). Many empty sides make
sum_ask and sum_bid loose bounds; read sum_mid alongside them.

Events that are not partitions ("above X" ladders) are skipped: their prices
do not sum to anything meaningful.

Usage:
    python event_overround.py --event KXHIGHNY-26DEC19 --db data/kalshi.sqlite
    python event_overround.py --series KXHIGHNY --step 60 --csv overround.csv
    python event_overround.py --live KXHIGHNY KXINX
    python event_overround.py --demo

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import statistics
import sys
from collections import defaultdict
from typing import Optional

from kalshi_public import PublicClient, event_partition, fp, parse_time
import kalshi_store as store

LONGSHOT_MAX = 0.20


def sums(quotes: list[tuple[Optional[float], Optional[float]]]) -> dict:
    """quotes: (yes_bid, yes_ask) per bracket; None = side missing."""
    sb = sa = sm = ls = 0.0
    no_bid = no_ask = 0
    for b, a in quotes:
        if b is None or b <= 0:
            b, no_bid = 0.0, no_bid + 1
        if a is None or a >= 1:
            a, no_ask = 1.0, no_ask + 1
        mid = (a + b) / 2
        sb, sa, sm = sb + b, sa + a, sm + mid
        if mid <= LONGSHOT_MAX:
            ls += mid
    return {"n": len(quotes), "n_no_bid": no_bid, "n_no_ask": no_ask, "sum_bid": round(sb, 4),
            "sum_ask": round(sa, 4), "sum_mid": round(sm, 4), "longshot_mid": round(ls, 4)}


def event_series(con, event: str, period: int, step_min: int) -> list[dict]:
    markets = [dict(r) for r in store.event_markets(con, event)]
    if not markets:
        return []
    part = event_partition(markets)
    if not part["is_partition"]:
        return []
    cs: dict[str, tuple[list[int], list[tuple]]] = {}
    for m in markets:
        rows = con.execute("SELECT end_ts, yes_bid_close, yes_ask_close FROM candles "
                           "WHERE ticker=? AND period=? ORDER BY end_ts", (m["ticker"], period)).fetchall()
        cs[m["ticker"]] = ([r[0] for r in rows], [(r[1], r[2]) for r in rows])
    first = min((v[0][0] for v in cs.values() if v[0]), default=None)
    close = max(m["close_time"] for m in markets)
    if first is None:
        return []
    out = []
    t = first
    while t <= close:
        quotes = []
        for m in markets:
            ts, q = cs[m["ticker"]]
            i = bisect.bisect_right(ts, t) - 1          # last candle with end_ts <= t
            quotes.append(q[i] if i >= 0 else (None, None))
        row = {"event": event, "ts": t, "hours_to_close": round((close - t) / 3600, 2)}
        row.update(sums(quotes))
        out.append(row)
        t += step_min * 60
    return out


def live_snapshot(client: PublicClient, series: str) -> list[dict]:
    by_event: dict[str, list[dict]] = defaultdict(list)
    for m in client.paginate("/markets", "markets", {"series_ticker": series, "status": "open",
                                                     "limit": 1000}):
        by_event[m["event_ticker"]].append(m)
    out = []
    for ev, ms in sorted(by_event.items()):
        part = event_partition(ms)
        if not part["is_partition"]:
            continue
        quotes = [(fp(m.get("yes_bid_dollars")), fp(m.get("yes_ask_dollars"))) for m in ms]
        close = max(parse_time(m["close_time"]) for m in ms)
        row = {"event": ev, "close_time": close.isoformat()}
        row.update(sums(quotes))
        out.append(row)
    return out


def print_rows(rows: list[dict], keys: list[str]) -> None:
    print("  ".join(f"{k:>14}" for k in keys))
    for r in rows:
        print("  ".join(f"{str(r.get(k, '')):>14}" for k in keys))


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi event overround")
    p.add_argument("--event")
    p.add_argument("--series", nargs="+")
    p.add_argument("--live", nargs="+", metavar="SERIES", help="snapshot open events now")
    p.add_argument("--db", default=store.DEFAULT_DB)
    p.add_argument("--period", type=int, default=60, choices=[1, 60, 1440])
    p.add_argument("--step", type=int, default=60, help="minutes between samples")
    p.add_argument("--csv", help="write all samples to this CSV")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()

    if args.demo:
        q = [(0.0, 0.02), (0.05, 0.07), (0.30, 0.33), (0.45, 0.48), (0.12, 0.14), (0.02, 0.04)]
        print("Six-bracket event, (yes_bid, yes_ask) per bracket:", q)
        print(sums(q))
        return
    if args.live:
        c = PublicClient()
        for s in args.live:
            rows = live_snapshot(c, s)
            print(f"\n{s}: {len(rows)} open range events")
            print_rows(rows, ["event", "n", "n_no_bid", "n_no_ask", "sum_bid", "sum_mid", "sum_ask", "longshot_mid"])
        return
    con = store.connect(args.db)
    if args.event:
        events = [args.event]
    elif args.series:
        q = f"SELECT DISTINCT event_ticker FROM markets WHERE series_ticker IN ({','.join('?' * len(args.series))}) ORDER BY close_time"
        events = [r[0] for r in con.execute(q, args.series)]
    else:
        p.error("give --event, --series, --live or --demo")
    all_rows = []
    for ev in events:
        rows = event_series(con, ev, args.period, args.step)
        if not rows:
            print(f"{ev}: skipped (not a partition, or no candles at {args.period}m)", file=sys.stderr)
            continue
        all_rows += rows
        med = statistics.median(r["sum_mid"] for r in rows)
        print(f"{ev}: {len(rows)} samples, median sum_mid {med:.3f}, "
              f"last sum_ask {rows[-1]['sum_ask']:.3f}")
    if args.csv and all_rows:
        with open(args.csv, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(all_rows[0].keys()))
            w.writeheader()
            w.writerows(all_rows)
        print(f"wrote {len(all_rows)} rows to {args.csv}")


if __name__ == "__main__":
    main()
