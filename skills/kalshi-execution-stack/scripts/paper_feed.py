#!/usr/bin/env python3
"""Drive the paper exchange from Kalshi's live public data (no API key).

One `step()`:
  1. books     GET /markets/orderbooks for every ticker with a resting order
               (and any extra tickers a strategy asked to watch); caps each
               order's queue position at what is displayed
  2. trades    sweep GET /markets/trades since the last sweep and apply each
               print, in time order, to the resting orders on that ticker
  3. settle    for tickers with paper positions whose market has finalized,
               settle on Kalshi's official `result`

A strategy loop calls `feed.watch(tickers)` and `feed.refresh_books()` before
it places orders (post-only needs the current book), then `feed.step()` on
a timer. REST polling misses nothing Kalshi returns from /markets/trades, but
books are point-in-time snapshots; between snapshots the queue estimate only
moves on prints.

Usage:
    python paper_feed.py --state paper/state.json --ledger paper/ledger.jsonl --interval 10
    python paper_feed.py --demo        # offline, with a fake client

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "kalshi-history" / "scripts"))

from kalshi_public import PublicClient, parse_trade  # noqa: E402
from paper_exchange import OrderIntent, PaperExchange  # noqa: E402


class RestFeed:
    def __init__(self, exchange: PaperExchange, client: Optional[PublicClient] = None,
                 start_ts: Optional[float] = None):
        self.ex = exchange
        self.client = client or PublicClient()
        self.last_ts = int(start_ts if start_ts is not None else time.time())
        self.seen: set[str] = set()
        self.watched: set[str] = set()

    def watch(self, tickers) -> None:
        self.watched.update(tickers)

    def tickers(self) -> list[str]:
        t = {o.ticker for o in self.ex.resting_orders()} | self.watched
        for ps in self.ex.positions.values():
            t |= {p.ticker for p in ps.values() if p.count}
        return sorted(t)

    def refresh_books(self, tickers: Optional[list[str]] = None) -> None:
        tickers = tickers or self.tickers()
        if tickers:
            for tk, book in self.client.orderbooks(tickers).items():
                self.ex.update_book(tk, book)

    def poll_trades(self) -> int:
        live = {o.ticker for o in self.ex.resting_orders()}
        if not live:
            self.last_ts = int(time.time())
            return 0
        prints = []
        newest = self.last_ts
        for raw in self.client.paginate("/markets/trades", "trades",
                                        {"min_ts": self.last_ts, "limit": 1000}):
            t = parse_trade(raw)
            newest = max(newest, int(t["ts"]))
            if t["trade_id"] in self.seen or t["ticker"] not in live:
                continue
            self.seen.add(t["trade_id"])
            prints.append(t)
        for t in sorted(prints, key=lambda x: x["ts"]):
            self.ex.on_trade(t["ticker"], t["yes_price"], t["count"], t["taker_side"], t["ts"])
        self.last_ts = newest
        if len(self.seen) > 500_000:
            self.seen = set(list(self.seen)[-100_000:])
        return len(prints)

    def settle_finished(self) -> list[tuple[str, str]]:
        held = set()
        for ps in self.ex.positions.values():
            held |= {p.ticker for p in ps.values() if p.count}
        held |= {o.ticker for o in self.ex.resting_orders()}
        done = []
        for tk in sorted(held):
            m = self.client.market(tk)
            if m and m.get("result") in ("yes", "no") and m.get("status") in ("finalized", "determined", "settled"):
                self.ex.settle(tk, m["result"])
                done.append((tk, m["result"]))
        return done

    def step(self, settle: bool = True) -> dict:
        self.refresh_books()
        n = self.poll_trades()
        settled = self.settle_finished() if settle else []
        self.ex.save()
        return {"prints_applied": n, "settled": settled,
                "resting": len(self.ex.resting_orders())}


class _FakeClient:
    """Offline stand-in for PublicClient used by --demo and the tests."""

    def __init__(self, books, trades, markets):
        self.books, self.trades, self.markets = books, trades, markets

    def orderbooks(self, tickers):
        return {t: self.books.get(t, {"yes": [], "no": []}) for t in tickers}

    def paginate(self, path, key, params):
        return [t for t in self.trades if t["_ts"] >= params["min_ts"]]

    def market(self, ticker):
        return self.markets.get(ticker)


def run_demo() -> None:
    tk = "KXHIGHNY-26DEC21-B44.5"
    t0 = 1_797_800_000
    ex = PaperExchange(starting_cash=100.0, clock=lambda: t0)
    trades = [{"_ts": t0 + 5, "trade_id": "a", "ticker": tk, "created_time": "2026-12-20T20:53:25Z",
               "yes_price_dollars": "0.0900", "count_fp": "40.00", "taker_outcome_side": "yes"}]
    fake = _FakeClient({tk: {"yes": [(0.08, 40.0)], "no": [(0.91, 10.0)]}}, trades,
                       {tk: {"result": "no", "status": "finalized"}})
    feed = RestFeed(ex, client=fake, start_ts=t0)
    feed.watch([tk])
    feed.refresh_books()
    print("place NO 0.91 x 5:", ex.place(OrderIntent(tk, "no", 0.91, 5, "fade")))
    print("step:", feed.step())
    print("summary:", ex.summary("fade"))


def main() -> None:
    p = argparse.ArgumentParser(description="Live public-data feed for the paper exchange")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--state", default="paper/state.json")
    p.add_argument("--ledger", default="paper/ledger.jsonl")
    p.add_argument("--interval", type=float, default=10.0)
    p.add_argument("--once", action="store_true")
    args = p.parse_args()
    if args.demo:
        run_demo()
        return
    ex = PaperExchange(state_file=args.state, ledger_file=args.ledger)
    feed = RestFeed(ex)
    while True:
        print(time.strftime("%H:%M:%S"), feed.step(), flush=True)
        if args.once:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
