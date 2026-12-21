#!/usr/bin/env python3
"""Record Kalshi trade prints, live (poll) or after the fact (backfill).

Maker strategies can only be replayed honestly against the trades that
actually printed, and the trade tape cannot be rebuilt later at full detail
once you need it, so start recording on day one.

  poll      follow GET /markets/trades (all markets, public, no key) from a
            start time forward; keep prints whose ticker starts with one of
            --series (or all); dedupe by trade_id; write every print once.
  backfill  every trade for markets already in the store, from the live or
            the historical tier (/historical/trades) as the cutoff dictates.

Output, either or both:
  --out DIR   daily gzip CSVs in the kalshi-stack firehose format
              (ts_ms,ticker,yes_price_decicents,count_fp,taker_side), so
              kalshi-stack's backtest toolkit can replay them unchanged
  --db FILE   the kalshi-history SQLite `trades` table

taker_side is the outcome the taker ended up long (Kalshi's
taker_outcome_side): "yes" = taker bought YES or sold NO. A resting NO bid at
q is filled by prints with taker_side "yes" at YES price >= 1 - q.

This is the keyless REST equivalent of kalshi-stack's WebSocket firehose
recorder (which needs API keys). Polling sees every print Kalshi returns;
run it on an always-on machine and restart it on failure (it resumes from
the newest print it has written).

Usage:
    python record_trades.py poll --series KXHIGH KXINX KXBTC --out data/firehose
    python record_trades.py poll --out data/firehose --once        # one sweep
    python record_trades.py backfill --series KXHIGHNY --db data/kalshi.sqlite
    python record_trades.py --demo

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional

from kalshi_public import PublicClient, parse_trade
import kalshi_store as store

STATE_FILE = "recorder_state.json"


def firehose_line(t: dict) -> str:
    """One kalshi-stack firehose row. Price in tenths of a cent (21.0c -> 210)."""
    deci = int(round(t["yes_price"] * 1000))
    return f"{int(round(t['ts'] * 1000))},{t['ticker']},{deci},{t['count']:.2f},{t['taker_side']}\n"


def write_firehose(out_dir: str, trades: list[dict]) -> int:
    """Append prints (ascending by time) to firehose_YYYY-MM-DD.csv.gz by UTC day."""
    os.makedirs(out_dir, exist_ok=True)
    by_day: dict[str, list[str]] = {}
    for t in sorted(trades, key=lambda x: (x["ts"], x["trade_id"])):
        day = datetime.fromtimestamp(t["ts"], tz=timezone.utc).strftime("%Y-%m-%d")
        by_day.setdefault(day, []).append(firehose_line(t))
    for day, lines in by_day.items():
        # each append is a new gzip member; gzip readers concatenate members
        with gzip.open(os.path.join(out_dir, f"firehose_{day}.csv.gz"), "at") as fh:
            fh.writelines(lines)
    return sum(len(v) for v in by_day.values())


class Dedupe:
    """Remembers recent trade_ids (min_ts is in whole seconds, so the newest
    second is re-read on every poll)."""

    def __init__(self, size: int = 200_000):
        self.size, self.ids = size, OrderedDict()

    def new(self, trade_id: str) -> bool:
        if trade_id in self.ids:
            return False
        self.ids[trade_id] = None
        if len(self.ids) > self.size:
            self.ids.popitem(last=False)
        return True


def keep(ticker: str, prefixes: Optional[list[str]]) -> bool:
    return not prefixes or any(ticker.startswith(p) for p in prefixes)


def sweep(client: PublicClient, min_ts: int, prefixes, dedupe: Dedupe,
          max_ts: Optional[int] = None) -> list[dict]:
    """All prints at/after min_ts (and at/before max_ts) not seen before."""
    out = []
    params = {"min_ts": min_ts, "max_ts": max_ts, "limit": 1000}
    for raw in client.paginate("/markets/trades", "trades", params):
        t = parse_trade(raw)
        if keep(t["ticker"], prefixes) and dedupe.new(t["trade_id"]):
            out.append(t)
    return out


def load_state(path: str) -> dict:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def poll(args) -> None:
    client = PublicClient()
    con = store.connect(args.db) if args.db else None
    state_path = os.path.join(args.out or ".", STATE_FILE)
    state = load_state(state_path)
    min_ts = int(state.get("last_ts", time.time() - args.lookback))
    dedupe = Dedupe()
    for tid in state.get("boundary_ids", []):
        dedupe.new(tid)
    while True:
        started = time.time()
        trades = sweep(client, min_ts, args.series, dedupe)
        if trades:
            if args.out:
                write_firehose(args.out, trades)
            if con is not None:
                store.upsert_trades(con, trades)
                con.commit()
            newest = max(t["ts"] for t in trades)
            min_ts = int(newest)
            boundary = [t["trade_id"] for t in trades if int(t["ts"]) == min_ts]
            state = {"last_ts": min_ts, "boundary_ids": boundary}
            if args.out:
                save_state(state_path, state)
        print(f"{datetime.now(timezone.utc):%H:%M:%S} +{len(trades)} prints "
              f"(from {datetime.fromtimestamp(min_ts, tz=timezone.utc):%H:%M:%S}Z, "
              f"{client.requests} requests)", flush=True)
        if args.once:
            return
        time.sleep(max(0.0, args.interval - (time.time() - started)))


def backfill(args) -> None:
    args.db = args.db or store.DEFAULT_DB   # backfill reads its market list from the store
    client = PublicClient()
    con = store.connect(args.db)
    cutoff = client.cutoff().get("trades_created_ts")
    cutoff_ts = cutoff.timestamp() if cutoff else 0
    sql = "SELECT ticker, open_time, close_time FROM markets"
    params: list = []
    if args.series:
        sql += " WHERE " + " OR ".join("ticker LIKE ?" for _ in args.series)
        params = [f"{s}%" for s in args.series]
    rows = con.execute(sql, params).fetchall()
    total = 0
    for i, m in enumerate(rows, 1):
        trades = []
        tiers = []
        if (m["open_time"] or 0) < cutoff_ts:
            tiers.append("/historical/trades")
        if (m["close_time"] or 0) >= cutoff_ts:
            tiers.append("/markets/trades")
        for path in tiers:
            for raw in client.paginate(path, "trades", {"ticker": m["ticker"], "limit": 1000}):
                trades.append(parse_trade(raw))
        total += store.upsert_trades(con, trades)
        con.commit()                     # short write transactions: the recorder may share the DB
        if args.out and trades:
            write_firehose(args.out, trades)
        if i % 25 == 0:
            print(f"  {i}/{len(rows)} markets, {total} new prints")
    con.commit()
    print(f"{len(rows)} markets, {total} new prints -> {args.db}")


def run_demo() -> None:
    raw = {"trade_id": "0728ccfd-eb21", "ticker": "KXHIGHNY-26DEC21-B44.5",
           "created_time": "2026-12-21T03:15:54.741435Z", "yes_price_dollars": "0.0700",
           "no_price_dollars": "0.9300", "count_fp": "334.00",
           "taker_outcome_side": "yes", "taker_book_side": "bid", "is_block_trade": False}
    t = parse_trade(raw)
    print("API trade      :", json.dumps(raw))
    print("normalized     :", t)
    print("firehose row   :", firehose_line(t).strip())
    print("A resting NO bid at $0.93 or more would have been eligible to fill on this print"
          " (taker bought YES at $0.07 = sold NO at $0.93).")


def main() -> None:
    p = argparse.ArgumentParser(description="Record Kalshi trade prints")
    p.add_argument("--demo", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    for name in ("poll", "backfill"):
        s = sub.add_parser(name)
        s.add_argument("--series", nargs="*", help="ticker prefixes to keep (e.g. KXHIGH KXBTC)")
        s.add_argument("--out", help="directory for firehose CSV.gz files")
        s.add_argument("--db", help="kalshi-history SQLite store (backfill default: $KALSHI_HISTORY_DB or data/kalshi_history.sqlite)")
    sp = sub.choices["poll"]
    sp.add_argument("--interval", type=float, default=5.0, help="seconds between sweeps")
    sp.add_argument("--lookback", type=int, default=300, help="seconds of history on first start")
    sp.add_argument("--once", action="store_true", help="one sweep, then exit")
    args = p.parse_args()
    if args.demo or args.cmd is None:
        run_demo()
    elif args.cmd == "poll":
        if not (args.out or args.db):
            p.error("give --out and/or --db")
        poll(args)
    else:
        backfill(args)


if __name__ == "__main__":
    main()
