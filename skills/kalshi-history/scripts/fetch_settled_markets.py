#!/usr/bin/env python3
"""Fetch settled Kalshi markets for a set of series into the local store.

For each series and date range (on market close time) this pulls every
finalized market from BOTH tiers Kalshi splits its data into:

  live        GET /markets?series_ticker=&status=settled&min_settled_ts=...
  historical  GET /historical/markets?series_ticker=   (settled before the
              cutoff in GET /historical/cutoff; no date filter, newest first)

and stores bracket bounds, times, Kalshi's official `result` and
`expiration_value`. It then validates what it stored:

  1. result cross-check  expiration_value under the market's strike_type
                         must reproduce Kalshi's result (catches a misread
                         bracket, e.g. treating inclusive bounds as half-open)
  2. event partition     range events must tile the number line with exactly
                         one YES; "above X" ladders are reported as nested

Kalshi's result is always the truth stored and used downstream; the checks
only flag where our reading of a contract disagrees with it. Exit code 1 if
any result mismatch is found.

Usage:
    python fetch_settled_markets.py --series KXHIGHNY KXINX --start 2026-11-01 --end 2026-12-20
    python fetch_settled_markets.py --series KXBTC --start 2026-12-01 --db data/k.sqlite
    python fetch_settled_markets.py --series KXBTC KXETH --start 2026-10-01 --event-hour 17
    python fetch_settled_markets.py --demo          # offline, canned markets

Cost: hourly series are big (KXBTC lists ~24 events x ~40-80 brackets a day),
and public requests are rate limited to a few per second. For one event a day
(the 5 pm daily crypto range), use --event-hour 17: it builds the event tickers
(KXBTC-26DEC0517 = Dec 5 2026, 17:00 New York) and fetches only those, one or
two requests per day instead of every hourly event.

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from kalshi_public import (PublicClient, check_result, event_partition, parse_time,
                           to_epoch)
import kalshi_store as store


def _day(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def fetch_live(client: PublicClient, series: str, start: datetime, end: datetime) -> list[dict]:
    params = {"series_ticker": series, "status": "settled", "limit": 1000,
              "min_settled_ts": to_epoch(start), "max_settled_ts": to_epoch(end + timedelta(days=8))}
    return list(client.paginate("/markets", "markets", params))


def fetch_historical(client: PublicClient, series: str, start: datetime,
                     max_pages: Optional[int] = None) -> list[dict]:
    """Archived markets come newest first; stop after a full page that is
    entirely older than `start` (only while the order really is newest-first)."""
    out: list[dict] = []
    params = {"series_ticker": series, "limit": 1000}
    pages, last_close = 0, None
    cursor_seen: set[str] = set()
    while True:
        data = client.get("/historical/markets", params)
        page = data.get("markets") or []
        out.extend(page)
        pages += 1
        closes = [parse_time(m.get("close_time")) for m in page]
        closes = [c for c in closes if c]
        ordered = all(a >= b for a, b in zip(closes, closes[1:])) and \
            (last_close is None or not closes or closes[0] <= last_close)
        if closes:
            last_close = closes[-1]
        cursor = data.get("cursor") or ""
        if (not cursor or cursor in cursor_seen or (max_pages and pages >= max_pages)
                or (ordered and closes and max(closes) < start)):
            return out
        cursor_seen.add(cursor)
        params["cursor"] = cursor


def event_tickers_at_hour(series: str, start: datetime, end: datetime, hour: int) -> list[str]:
    """Daily event tickers like KXBTC-26DEC0517 for each date in [start, end]."""
    out, d = [], start.date()
    while d <= end.date():
        out.append(f"{series}-{d:%y}{d.strftime('%b').upper()}{d:%d}{hour:02d}")
        d += timedelta(days=1)
    return out


def fetch_events(client: PublicClient, events: list[str]) -> list[dict]:
    """Settled markets of specific events, from the live tier, else the archive."""
    out = []
    for ev in events:
        ms = [m for m in client.paginate("/markets", "markets", {"event_ticker": ev, "limit": 1000})
              if m.get("result") in ("yes", "no")]
        if not ms:
            ms = [m for m in client.paginate("/historical/markets", "markets",
                                             {"event_ticker": ev, "limit": 1000})
                  if m.get("result") in ("yes", "no")]
        out += ms
    return out


def in_range(m: dict, start: datetime, end: datetime) -> bool:
    ct = parse_time(m.get("close_time"))
    return ct is not None and start <= ct < end + timedelta(days=1)


def validate(markets: list[dict]) -> dict:
    """Result cross-check per market and partition check per event."""
    mismatches, unchecked = [], 0
    by_event: dict[str, list[dict]] = defaultdict(list)
    for m in markets:
        r = check_result(m)
        if r["status"] == "MISMATCH":
            mismatches.append((m["ticker"], r))
        elif r["status"] == "unchecked":
            unchecked += 1
        by_event[m["event_ticker"]].append(m)
    partitions = nested = bad_yes = 0
    problems = []
    for ev, ms in by_event.items():
        part = event_partition(ms)
        if part["is_partition"]:
            partitions += 1
            yes = sum(1 for m in ms if m.get("result") == "yes")
            if all(m.get("result") in ("yes", "no") for m in ms) and yes != 1:
                bad_yes += 1
                problems.append(f"{ev}: partition with {yes} YES results")
        else:
            nested += 1
    return {"markets": len(markets), "events": len(by_event), "mismatches": mismatches,
            "unchecked": unchecked, "partition_events": partitions,
            "non_partition_events": nested, "partition_yes_errors": bad_yes,
            "problems": problems}


def print_report(v: dict) -> None:
    print(f"markets {v['markets']}  events {v['events']}  "
          f"(range partitions {v['partition_events']}, other {v['non_partition_events']})")
    print(f"result cross-check: {v['markets'] - v['unchecked'] - len(v['mismatches'])} ok, "
          f"{len(v['mismatches'])} MISMATCH, {v['unchecked']} not checkable")
    for t, r in v["mismatches"][:20]:
        print(f"  MISMATCH {t}: Kalshi={r['result']} ours={r['predicted']}")
    for p in v["problems"][:20]:
        print(f"  PARTITION {p}")


def demo_markets() -> list[dict]:
    """KXHIGHNY-26DEC19 as Kalshi returned it (high was 41F)."""
    base = {"event_ticker": "KXHIGHNY-26DEC19", "status": "finalized",
            "expiration_value": "41.00", "close_time": "2026-12-20T04:59:00Z"}
    rows = [("T40", "less", None, 40, "no"), ("B40.5", "between", 40, 41, "yes"),
            ("B42.5", "between", 42, 43, "no"), ("B44.5", "between", 44, 45, "no"),
            ("B46.5", "between", 46, 47, "no"), ("T47", "greater", 47, None, "no")]
    return [dict(base, ticker=f"KXHIGHNY-26DEC19-{s}", strike_type=st, floor_strike=f,
                 cap_strike=c, result=r) for s, st, f, c, r in rows]


def main() -> None:
    p = argparse.ArgumentParser(description="Fetch settled Kalshi markets into the store")
    p.add_argument("--series", nargs="+", help="series tickers, e.g. KXHIGHNY KXBTC KXINX")
    p.add_argument("--start", help="first close date, YYYY-MM-DD (UTC)")
    p.add_argument("--end", help="last close date, YYYY-MM-DD (UTC; default today)")
    p.add_argument("--db", default=store.DEFAULT_DB)
    p.add_argument("--max-pages", type=int, default=None, help="cap historical pages per series")
    p.add_argument("--event-hour", type=int, help="only the daily event closing at this New York "
                                                  "hour (e.g. 17 for KXBTC/KXETH daily ranges)")
    p.add_argument("--demo", action="store_true", help="validate canned markets offline")
    args = p.parse_args()

    if args.demo:
        v = validate(demo_markets())
        print_report(v)
        bad = dict(demo_markets()[1], strike_type="between", floor_strike=40, cap_strike=40.99)
        print("\nSame bracket read as half-open [40, 41):", check_result(bad))
        return
    if not args.series or not args.start:
        p.error("--series and --start are required (or use --demo)")

    start = _day(args.start)
    end = _day(args.end) if args.end else datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0)
    client = PublicClient()
    con = store.connect(args.db)
    cutoff = client.cutoff().get("market_settled_ts")
    all_markets: list[dict] = []
    for series in args.series:
        try:
            store.upsert_series(con, client.series(series))
            con.commit()                 # never hold the write lock across network calls
        except Exception as e:                                   # noqa: BLE001
            print(f"{series}: series metadata unavailable ({e})", file=sys.stderr)
        if args.event_hour is not None:
            got = fetch_events(client, event_tickers_at_hour(series, start, end, args.event_hour))
            store.upsert_markets(con, got, "event")
            con.commit()
            print(f"{series}: {len(got)} settled markets in {len({m['event_ticker'] for m in got})} "
                  f"events at {args.event_hour:02d}:00 ({client.requests} requests so far)")
            all_markets += got
            continue
        live = [m for m in fetch_live(client, series, start, end) if in_range(m, start, end)]
        hist: list[dict] = []
        if cutoff is None or start < cutoff:
            hist = [m for m in fetch_historical(client, series, start, args.max_pages)
                    if in_range(m, start, end)]
        seen = {m["ticker"] for m in live}
        hist = [m for m in hist if m["ticker"] not in seen]
        store.upsert_markets(con, live, "live")
        store.upsert_markets(con, hist, "historical")
        con.commit()
        print(f"{series}: {len(live)} live + {len(hist)} historical settled markets "
              f"({client.requests} requests so far)")
        all_markets += live + hist
    v = validate(all_markets)
    print_report(v)
    print(f"stored in {args.db}")
    sys.exit(1 if v["mismatches"] else 0)


if __name__ == "__main__":
    main()
