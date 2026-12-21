#!/usr/bin/env python3
"""Fetch candlesticks for markets already in the store.

For each selected market, requests candles from its open to its close at the
chosen period (1, 60 or 1440 minutes), split into chunks of at most 5,000
periods (Kalshi rejects longer requests). Markets settled before the
historical cutoff are read from /historical/markets/{ticker}/candlesticks;
others from /series/{series}/markets/{ticker}/candlesticks.

Each candle holds OHLC for the best YES bid, the YES ask (1 - best NO bid)
and the traded YES price, plus volume and open interest. `end_ts` is the
INCLUSIVE end of the period: a decision at time T may only use candles with
end_ts <= T (a candle that contains T is look-ahead).

Usage:
    python fetch_candles.py --series KXHIGHNY --start 2026-12-01 --period 60
    python fetch_candles.py --event KXHIGHNY-26DEC19 --period 1
    python fetch_candles.py --demo

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from kalshi_public import KalshiHTTPError, PublicClient
import kalshi_store as store

MAX_PERIODS = 5000


def chunks(start_ts: int, end_ts: int, period_min: int) -> list[tuple[int, int]]:
    """Split [start_ts, end_ts] into windows of <= MAX_PERIODS periods."""
    span = MAX_PERIODS * period_min * 60
    out, s = [], start_ts
    while s <= end_ts:
        e = min(s + span - period_min * 60, end_ts)
        out.append((s, e))
        s = e + 1
    return out


def fetch_market_candles(client: PublicClient, ticker: str, series: str, open_ts: int,
                         close_ts: int, period: int, historical: bool) -> list[dict]:
    path = (f"/historical/markets/{ticker}/candlesticks" if historical
            else f"/series/{series}/markets/{ticker}/candlesticks")
    out: list[dict] = []
    for s, e in chunks(open_ts, close_ts, period):
        data = client.get(path, {"start_ts": s, "end_ts": e, "period_interval": period})
        out.extend(data.get("candlesticks") or [])
    return out


def select_markets(con, series=None, event=None, start=None, end=None):
    sql, args = "SELECT * FROM markets WHERE 1=1", []
    if series:
        sql += f" AND series_ticker IN ({','.join('?' * len(series))})"
        args += series
    if event:
        sql += " AND event_ticker=?"
        args.append(event)
    if start:
        sql += " AND close_time >= ?"
        args.append(start)
    if end:
        sql += " AND close_time < ?"
        args.append(end)
    return con.execute(sql + " ORDER BY close_time", args).fetchall()


def main() -> None:
    p = argparse.ArgumentParser(description="Fetch Kalshi candlesticks into the store")
    p.add_argument("--series", nargs="+")
    p.add_argument("--event")
    p.add_argument("--start", help="first close date YYYY-MM-DD")
    p.add_argument("--end", help="close date (exclusive) YYYY-MM-DD")
    p.add_argument("--period", type=int, default=60, choices=[1, 60, 1440])
    p.add_argument("--db", default=store.DEFAULT_DB)
    p.add_argument("--skip-existing", action="store_true",
                   help="skip markets that already have candles at this period")
    p.add_argument("--demo", action="store_true", help="show the chunking plan offline")
    args = p.parse_args()

    if args.demo:
        o = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
        c = o + 10 * 86400
        for per in (1, 60):
            print(f"10-day market at {per}-minute candles -> {len(chunks(o, c, per))} request(s)")
        return
    if not (args.series or args.event):
        p.error("give --series or --event (markets must be fetched first)")

    day = lambda s: int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    con = store.connect(args.db)
    client = PublicClient()
    cutoff = client.cutoff().get("market_settled_ts")
    cutoff_ts = cutoff.timestamp() if cutoff else 0
    rows = select_markets(con, args.series, args.event,
                          day(args.start) if args.start else None,
                          day(args.end) if args.end else None)
    if not rows:
        sys.exit("no matching markets in the store; run fetch_settled_markets.py first")
    total = 0
    for i, m in enumerate(rows, 1):
        if args.skip_existing and con.execute(
                "SELECT 1 FROM candles WHERE ticker=? AND period=? LIMIT 1",
                (m["ticker"], args.period)).fetchone():
            continue
        # archived iff settled before the cutoff; close_time is a safe proxy
        # because settlement never precedes close. Fall back on 404 either way.
        hist = (m["close_time"] or 0) < cutoff_ts and m["result"] in ("yes", "no")
        try:
            cs = fetch_market_candles(client, m["ticker"], m["series_ticker"],
                                      int(m["open_time"]), int(m["close_time"]), args.period, hist)
        except KalshiHTTPError as e:
            if e.status not in (400, 404):
                raise
            cs = fetch_market_candles(client, m["ticker"], m["series_ticker"],
                                      int(m["open_time"]), int(m["close_time"]), args.period, not hist)
        total += store.upsert_candles(con, m["ticker"], args.period, cs)
        con.commit()                     # short write transactions: the recorder may share the DB
        if i % 50 == 0:
            print(f"  {i}/{len(rows)} markets, {total} candles")
    con.commit()
    print(f"{len(rows)} markets, {total} candles at {args.period}m -> {args.db}")


if __name__ == "__main__":
    main()
