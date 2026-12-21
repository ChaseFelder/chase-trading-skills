#!/usr/bin/env python3
"""Local SQLite store for Kalshi research data (markets, candles, trades).

One file, standard library only, safe to re-run: every write is an upsert
keyed on Kalshi's own identifiers (market ticker, trade_id, candle end time).

Tables
  series   fee_type / fee_multiplier / settlement sources per series
  markets  one row per market: bracket bounds, times, Kalshi's official
           result and expiration_value, plus our cross-check of that result
  candles  OHLC of yes_bid / yes_ask / trade price per market and period
  trades   individual prints (taker_side = outcome the taker bought)

Prices are dollars (0.0-1.0), counts are contracts (fractional allowed),
times are UTC epoch seconds.

Usage:
    python kalshi_store.py --db data/kalshi.sqlite summary

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from typing import Iterable, Optional

from kalshi_public import check_result, fp, parse_time

DEFAULT_DB = os.environ.get("KALSHI_HISTORY_DB", "data/kalshi_history.sqlite")

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    series_ticker TEXT PRIMARY KEY, title TEXT, category TEXT, frequency TEXT,
    fee_type TEXT, fee_multiplier REAL, exchange_index INTEGER,
    settlement_sources TEXT, fetched_at REAL
);
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY, event_ticker TEXT, series_ticker TEXT,
    status TEXT, result TEXT, strike_type TEXT, floor_strike REAL, cap_strike REAL,
    expiration_value REAL, open_time REAL, close_time REAL,
    expected_expiration_time REAL, yes_sub_title TEXT, exchange_index INTEGER,
    volume REAL, open_interest REAL, rules_primary TEXT,
    result_check TEXT, source TEXT, fetched_at REAL
);
CREATE INDEX IF NOT EXISTS markets_event ON markets(event_ticker);
CREATE INDEX IF NOT EXISTS markets_series_close ON markets(series_ticker, close_time);
CREATE TABLE IF NOT EXISTS candles (
    ticker TEXT, period INTEGER, end_ts INTEGER,
    yes_bid_open REAL, yes_bid_high REAL, yes_bid_low REAL, yes_bid_close REAL,
    yes_ask_open REAL, yes_ask_high REAL, yes_ask_low REAL, yes_ask_close REAL,
    price_open REAL, price_high REAL, price_low REAL, price_close REAL,
    volume REAL, open_interest REAL,
    PRIMARY KEY (ticker, period, end_ts)
);
CREATE TABLE IF NOT EXISTS trades (
    trade_id TEXT PRIMARY KEY, ticker TEXT, ts REAL, yes_price REAL,
    count REAL, taker_side TEXT, is_block INTEGER
);
CREATE INDEX IF NOT EXISTS trades_ticker_ts ON trades(ticker, ts);
"""


def connect(path: str = DEFAULT_DB) -> sqlite3.Connection:
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    # The recorder and the fetchers may write at the same time: WAL lets readers
    # run during a write, and the timeout makes a writer wait for the lock
    # instead of failing with "database is locked".
    con = sqlite3.connect(path, timeout=120)
    con.row_factory = sqlite3.Row
    if path != ":memory:":
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=120000")
    con.executescript(SCHEMA)
    return con


def _epoch(s) -> Optional[float]:
    dt = parse_time(s) if isinstance(s, str) else None
    return dt.timestamp() if dt else None


def upsert_series(con: sqlite3.Connection, s: dict) -> None:
    con.execute(
        "INSERT OR REPLACE INTO series VALUES (?,?,?,?,?,?,?,?,?)",
        (s["ticker"], s.get("title"), s.get("category"), s.get("frequency"),
         s.get("fee_type"), s.get("fee_multiplier"), s.get("exchange_index"),
         json.dumps(s.get("settlement_sources") or []), time.time()))


def market_row(m: dict, source: str) -> tuple:
    series = m.get("series_ticker") or m["event_ticker"].split("-")[0]
    return (m["ticker"], m["event_ticker"], series, m.get("status"), m.get("result") or "",
            m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike"),
            fp(m.get("expiration_value")), _epoch(m.get("open_time")),
            _epoch(m.get("close_time")), _epoch(m.get("expected_expiration_time")),
            m.get("yes_sub_title"), m.get("exchange_index"),
            fp(m.get("volume_fp"), fp(m.get("volume"))),
            fp(m.get("open_interest_fp"), fp(m.get("open_interest"))),
            m.get("rules_primary"), check_result(m)["status"], source, time.time())


def upsert_markets(con: sqlite3.Connection, markets: Iterable[dict], source: str) -> int:
    rows = [market_row(m, source) for m in markets]
    con.executemany(f"INSERT OR REPLACE INTO markets VALUES ({','.join('?' * 20)})", rows)
    return len(rows)


def _ohlc(d: Optional[dict]) -> tuple:
    """Live candles use open_dollars..., archived ones use open... (both strings)."""
    d = d or {}
    return tuple(fp(d.get(f"{k}_dollars", d.get(k))) for k in ("open", "high", "low", "close"))


def upsert_candles(con: sqlite3.Connection, ticker: str, period: int,
                   candles: Iterable[dict]) -> int:
    rows = []
    for c in candles:
        rows.append((ticker, period, int(c["end_period_ts"]), *_ohlc(c.get("yes_bid")),
                     *_ohlc(c.get("yes_ask")), *_ohlc(c.get("price")),
                     fp(c.get("volume_fp"), fp(c.get("volume"))),
                     fp(c.get("open_interest_fp"), fp(c.get("open_interest")))))
    con.executemany(f"INSERT OR REPLACE INTO candles VALUES ({','.join('?' * 17)})", rows)
    return len(rows)


def upsert_trades(con: sqlite3.Connection, trades: Iterable[dict]) -> int:
    """`trades` are kalshi_public.parse_trade() dicts. Returns rows inserted."""
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?,?)",
        [(t["trade_id"], t["ticker"], t["ts"], t["yes_price"], t["count"],
          t["taker_side"], int(t["is_block"])) for t in trades])
    return con.total_changes - before


def event_markets(con: sqlite3.Connection, event_ticker: str) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM markets WHERE event_ticker=? ORDER BY floor_strike",
                       (event_ticker,)).fetchall()


def summary(con: sqlite3.Connection) -> dict:
    q = lambda sql: con.execute(sql).fetchone()[0]
    return {
        "series": q("SELECT COUNT(*) FROM series"),
        "markets": q("SELECT COUNT(*) FROM markets"),
        "events": q("SELECT COUNT(DISTINCT event_ticker) FROM markets"),
        "settled_markets": q("SELECT COUNT(*) FROM markets WHERE result IN ('yes','no')"),
        "result_mismatches": q("SELECT COUNT(*) FROM markets WHERE result_check='MISMATCH'"),
        "candles": q("SELECT COUNT(*) FROM candles"),
        "trades": q("SELECT COUNT(*) FROM trades"),
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi history store")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("cmd", nargs="?", default="summary", choices=["summary"])
    args = p.parse_args()
    print(json.dumps(summary(connect(args.db)), indent=2))


if __name__ == "__main__":
    main()
