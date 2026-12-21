#!/usr/bin/env python3
"""Honest paper exchange for Kalshi: resting orders fill only when real trades reach them.

The same fill semantics as kalshi-stack's market-mirror paper exchange,
in Python, for orders that rest for hours (kalshi-stack's mirror purges
resting orders after 15.5 minutes because it was built for 15-minute
crypto rounds, so it cannot paper-trade daily weather or index events).

Fill rules
  Post-only maker order (the default):
    - rejected if it would cross the book at placement (as Kalshi does)
    - joins the back of the queue at its price: `queue_ahead` = the
      displayed size at that price when it was placed
    - a trade print STRICTLY THROUGH its price fills it, up to the print's
      size (the taker would have hit it first)
    - a print AT its price first eats `queue_ahead`; only the overflow fills it
    - `queue_ahead` never exceeds the size later displayed at that price
      (people ahead can cancel; people behind cannot move ahead)
  Taker order (post_only=False): walks the opposite bids in the latest
    book snapshot up to its limit; the rest rests (GTC) or is cancelled (IOC).
  Settlement: on Kalshi's official result, $1.00 per winning contract.

Which prints reach which orders (Kalshi books hold bids only):
  BUY NO  at q: prints with taker_side "yes" and YES price >= 1 - q
  BUY YES at p: prints with taker_side "no"  and YES price <= p

Accounting is exact: prices in units of $0.0001 and counts in hundredths of
a contract, both integers. Fees come from kalshi_fees (per series fee type;
$0.0001 rounding by default, the direct-member rule). Every placement,
rejection, fill (tagged maker or taker), cancel and settlement is appended
to a JSONL ledger; state survives restarts.

Print replay of passive fills is an UPPER BOUND (see prediction-market-live-ops):
the prints that reach a resting order are adversely selected. Paper results
here are evidence for the next stage, not a forecast of live P&L.

Scope: buy-to-open and hold to settlement (what the wave-1 strategies do).
No selling or closing positions early, no amend; cancel and re-place instead.

Usage:
    python paper_exchange.py --demo
    python paper_exchange.py status --state paper/state.json

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_fees import DIRECT, fill_fee  # noqa: E402

PX = 10_000      # price units per dollar ($0.0001)
QTY = 100        # count units per contract (0.01 contract)


def px(dollars: float) -> int:
    return int(round(dollars * PX))


def qty(contracts: float) -> int:
    return int(round(contracts * QTY))


# ── Order intents and state ─────────────────────────────────────────
@dataclass
class OrderIntent:
    """What a strategy asks for. Price is the price of the side bought."""
    ticker: str
    side: str                 # "yes" or "no" (the outcome you buy)
    price: float              # dollars, on the market's price grid
    count: float              # contracts
    strategy: str = "default"
    post_only: bool = True
    time_in_force: str = "good_till_canceled"   # or "immediate_or_cancel"
    client_order_id: str = ""
    series: Optional[str] = None
    reason: str = ""

    def validate(self) -> None:
        if self.side not in ("yes", "no"):
            raise ValueError("side must be 'yes' or 'no'")
        if not 0.0 < self.price < 1.0:
            raise ValueError("price is in dollars, strictly between 0 and 1")
        if self.count <= 0:
            raise ValueError("count must be positive")
        if self.time_in_force not in ("good_till_canceled", "immediate_or_cancel"):
            raise ValueError("time_in_force must be good_till_canceled or immediate_or_cancel")
        if self.post_only and self.time_in_force != "good_till_canceled":
            raise ValueError("post_only is only valid with good_till_canceled (Kalshi rule)")


@dataclass
class PaperOrder:
    order_id: str
    ticker: str
    side: str
    price: int                # $0.0001 units
    count: int                # hundredths
    remaining: int
    queue_ahead: int
    strategy: str
    post_only: bool
    created_ts: float
    client_order_id: str = ""
    series: Optional[str] = None
    status: str = "resting"   # resting | filled | cancelled


@dataclass
class Position:
    ticker: str
    side: str
    count: int = 0            # hundredths
    cost: int = 0             # $0.0001 units, premium paid
    fees: int = 0             # $0.0001 units


# ── Exchange ────────────────────────────────────────────────────────
class PaperExchange:
    def __init__(self, state_file: Optional[str] = None, ledger_file: Optional[str] = None,
                 starting_cash: float = 1000.0, fee_precision: float = DIRECT,
                 fee_params: Optional[Callable[[str], dict]] = None,
                 clock: Callable[[], float] = time.time):
        self.state_file, self.ledger_file = state_file, ledger_file
        self.fee_precision = fee_precision
        self._fee_params = fee_params or (lambda series: {"fee_type": "quadratic",
                                                          "fee_multiplier": 1.0})
        self._fee_cache: dict[str, dict] = {}
        self.clock = clock
        self.books: dict[str, dict] = {}
        self.orders: dict[str, PaperOrder] = {}
        self.positions: dict[str, dict[str, Position]] = {}
        self.cash: dict[str, int] = {}
        self.realized: dict[str, int] = {}
        self.starting_cash = px(starting_cash)
        self._next_id = 1
        if state_file and os.path.exists(state_file):
            self._load()

    # ── persistence ──
    def _ledger(self, event: str, **data) -> None:
        if not self.ledger_file:
            return
        Path(self.ledger_file).parent.mkdir(parents=True, exist_ok=True)
        with open(self.ledger_file, "a") as fh:
            fh.write(json.dumps({"ts": self.clock(), "event": event, **data}) + "\n")

    def save(self) -> None:
        if not self.state_file:
            return
        state = {"orders": {k: asdict(v) for k, v in self.orders.items()},
                 "positions": {s: {k: asdict(p) for k, p in ps.items()}
                               for s, ps in self.positions.items()},
                 "cash": self.cash, "realized": self.realized,
                 "next_id": self._next_id}
        Path(self.state_file).parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(Path(self.state_file).parent))
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, self.state_file)

    def _load(self) -> None:
        with open(self.state_file) as fh:
            s = json.load(fh)
        self.orders = {k: PaperOrder(**v) for k, v in s["orders"].items()}
        self.positions = {st: {k: Position(**p) for k, p in ps.items()}
                          for st, ps in s["positions"].items()}
        self.cash = {k: int(v) for k, v in s["cash"].items()}
        self.realized = {k: int(v) for k, v in s.get("realized", {}).items()}
        self._next_id = int(s.get("next_id", 1))

    # ── helpers ──
    def _fees(self, series: Optional[str]) -> dict:
        key = series or ""
        if key not in self._fee_cache:
            self._fee_cache[key] = self._fee_params(series) if series else \
                {"fee_type": "quadratic", "fee_multiplier": 1.0}
        return self._fee_cache[key]

    def _fee(self, order: PaperOrder, price: int, count: int, is_taker: bool) -> int:
        fp = self._fees(order.series)
        f = fill_fee(price / PX, count / QTY, is_taker, fp["fee_type"],
                     fp["fee_multiplier"], self.fee_precision)
        return px(f)

    def _cash(self, strategy: str) -> int:
        return self.cash.setdefault(strategy, self.starting_cash)

    def _position(self, strategy: str, ticker: str, side: str) -> Position:
        ps = self.positions.setdefault(strategy, {})
        key = f"{ticker}|{side}"
        if key not in ps:
            ps[key] = Position(ticker, side)
        return ps[key]

    def _record_fill(self, o: PaperOrder, price: int, count: int, is_taker: bool, why: str) -> None:
        fee = self._fee(o, price, count, is_taker)
        cost = price * count // QTY
        pos = self._position(o.strategy, o.ticker, o.side)
        pos.count += count
        pos.cost += cost
        pos.fees += fee
        self.cash[o.strategy] = self._cash(o.strategy) - cost - fee
        o.remaining -= count
        if o.remaining == 0:
            o.status = "filled"
        self._ledger("fill", order_id=o.order_id, strategy=o.strategy, ticker=o.ticker,
                     side=o.side, price=price / PX, count=count / QTY, fee=fee / PX,
                     liquidity="taker" if is_taker else "maker", trigger=why)

    # ── market data in ──
    def update_book(self, ticker: str, book: dict) -> None:
        """book: kalshi_public.parse_orderbook() output (best bid first).
        Caps each resting order's queue_ahead at the size now displayed at
        its price on its own side."""
        self.books[ticker] = book
        for o in self._resting(ticker):
            shown = sum(qty(n) for p, n in book[o.side] if px(p) == o.price)
            o.queue_ahead = min(o.queue_ahead, shown)

    def on_trade(self, ticker: str, yes_price: float, count: float, taker_side: str,
                 ts: Optional[float] = None) -> list[tuple[str, float]]:
        """Apply one print. Returns [(order_id, contracts filled)]."""
        yp, left = px(yes_price), qty(count)
        # the side whose resting bids this print consumed, and its price
        side = "no" if taker_side == "yes" else "yes"
        side_price = PX - yp if side == "no" else yp
        fills = []
        # best (highest) bids are consumed first
        for o in sorted(self._resting(ticker, side), key=lambda x: (-x.price, x.created_ts)):
            if left <= 0:
                break
            if ts is not None and ts < o.created_ts:
                continue                       # print happened before the order existed
            if side_price < o.price:           # strictly through our price
                n = min(o.remaining, left)
                left -= n
                why = "print through"
            elif side_price == o.price:        # at our price: queue first
                eat = min(o.queue_ahead, left)
                o.queue_ahead -= eat
                left -= eat
                n = min(o.remaining, left)
                left -= n
                why = "print at price"
            else:
                continue
            if n > 0:
                self._record_fill(o, o.price, n, False, why)
                fills.append((o.order_id, n / QTY))
        return fills

    def settle(self, ticker: str, result: str) -> dict:
        """Settle every strategy's position in `ticker` on Kalshi's result."""
        if result not in ("yes", "no"):
            raise ValueError("result must be 'yes' or 'no' (scalar markets are out of scope)")
        for o in self._resting(ticker):
            o.status = "cancelled"
            self._ledger("expire", order_id=o.order_id, ticker=ticker, reason="market settled")
        out = {}
        for strategy, ps in self.positions.items():
            for side in ("yes", "no"):
                pos = ps.pop(f"{ticker}|{side}", None)
                if pos is None or pos.count == 0:
                    continue
                payout = pos.count * PX // QTY if side == result else 0
                pnl = payout - pos.cost - pos.fees
                self.cash[strategy] = self._cash(strategy) + payout
                self.realized[strategy] = self.realized.get(strategy, 0) + pnl
                out[f"{strategy}|{side}"] = pnl / PX
                self._ledger("settle", strategy=strategy, ticker=ticker, side=side,
                             result=result, count=pos.count / QTY, cost=pos.cost / PX,
                             fees=pos.fees / PX, payout=payout / PX, pnl=pnl / PX)
        return out

    # ── orders in ──
    def _resting(self, ticker: Optional[str] = None, side: Optional[str] = None) -> list[PaperOrder]:
        return [o for o in self.orders.values() if o.status == "resting"
                and (ticker is None or o.ticker == ticker) and (side is None or o.side == side)]

    def place(self, intent: OrderIntent) -> dict:
        """Returns {"status": "resting"|"filled"|"cancelled"|"rejected", ...}."""
        intent.validate()
        book = self.books.get(intent.ticker)
        if book is None:
            return self._reject(intent, "no_book: call update_book() for this ticker first")
        p, n = px(intent.price), qty(intent.count)
        if p % 100:
            return self._reject(intent, "price must be on the 1-cent grid (linear_cent markets)")
        opp = "yes" if intent.side == "no" else "no"
        # the cost of buying our side now = 1 - best opposite bid
        best_opp = book[opp][0][0] if book[opp] else None
        crosses = best_opp is not None and p >= PX - px(best_opp)
        worst_cost = p * n // QTY + px(fill_fee(intent.price, intent.count, True))
        if worst_cost > self._cash(intent.strategy):
            return self._reject(intent, "insufficient paper cash")
        if crosses and intent.post_only:
            return self._reject(intent, "post_only_cross: the order would take liquidity")
        oid = f"P{self._next_id:07d}"
        self._next_id += 1
        shown = sum(qty(c) for pr, c in book[intent.side] if px(pr) == p)
        o = PaperOrder(oid, intent.ticker, intent.side, p, n, n, shown, intent.strategy,
                       intent.post_only, self.clock(), intent.client_order_id, intent.series)
        self.orders[oid] = o
        self._ledger("place", order_id=oid, strategy=o.strategy, ticker=o.ticker, side=o.side,
                     price=p / PX, count=n / QTY, post_only=o.post_only,
                     queue_ahead=shown / QTY, reason=intent.reason)
        if crosses:                                    # taker: walk opposite bids
            for bid, size in book[opp]:
                take_price = PX - px(bid)              # our side's price at this level
                if take_price > p or o.remaining == 0:
                    break
                m = min(o.remaining, qty(size))
                self._record_fill(o, take_price, m, True, "crossed book")
        if o.remaining and intent.time_in_force == "immediate_or_cancel":
            o.status = "cancelled"
            self._ledger("cancel", order_id=oid, reason="IOC remainder", cancelled=o.remaining / QTY)
        return {"status": o.status, "order_id": oid, "filled": (n - o.remaining) / QTY,
                "remaining": o.remaining / QTY, "queue_ahead": o.queue_ahead / QTY}

    def _reject(self, intent: OrderIntent, why: str) -> dict:
        self._ledger("reject", strategy=intent.strategy, ticker=intent.ticker, side=intent.side,
                     price=intent.price, count=intent.count, reason=why)
        return {"status": "rejected", "reason": why}

    def cancel(self, order_id: str) -> dict:
        """Truthful cancel: 'cancelled' only if something was resting.
        Otherwise 'already_gone' with what happened (filled / cancelled),
        or 'not_found'. Never report a filled order as cancelled."""
        o = self.orders.get(order_id)
        if o is None:
            return {"outcome": "not_found", "order_id": order_id}
        if o.status != "resting":
            return {"outcome": "already_gone", "order_id": order_id, "final_status": o.status}
        o.status = "cancelled"
        self._ledger("cancel", order_id=order_id, cancelled=o.remaining / QTY,
                     filled=(o.count - o.remaining) / QTY)
        return {"outcome": "cancelled", "order_id": order_id, "cancelled": o.remaining / QTY,
                "filled_before_cancel": (o.count - o.remaining) / QTY}

    def cancel_all(self, strategy: Optional[str] = None, ticker: Optional[str] = None) -> list[dict]:
        return [self.cancel(o.order_id) for o in self._resting(ticker)
                if strategy is None or o.strategy == strategy]

    # ── reporting ──
    def resting_orders(self, strategy: Optional[str] = None) -> list[PaperOrder]:
        return [o for o in self._resting() if strategy is None or o.strategy == strategy]

    def open_positions(self, strategy: str) -> list[dict]:
        """Positions in cross_market_exposure.py's Kalshi format."""
        out = []
        for pos in self.positions.get(strategy, {}).values():
            if pos.count:
                out.append({"market": "kalshi", "event": pos.ticker.rsplit("-", 1)[0],
                            "ticker": pos.ticker, "side": pos.side,
                            "contracts": pos.count / QTY, "price": pos.cost / pos.count / PX * QTY,
                            "fees": pos.fees / PX})
        return out

    def summary(self, strategy: str) -> dict:
        return {"strategy": strategy, "cash": self._cash(strategy) / PX,
                "realized_pnl": self.realized.get(strategy, 0) / PX,
                "open_positions": len(self.open_positions(strategy)),
                "resting_orders": len(self.resting_orders(strategy))}


# ── demo ────────────────────────────────────────────────────────────
def run_demo() -> None:
    t = [1_000.0]
    ex = PaperExchange(starting_cash=100.0, clock=lambda: t[0])
    tk = "KXHIGHNY-26DEC21-B44.5"
    book = {"yes": [(0.08, 40.0), (0.07, 120.0)], "no": [(0.90, 25.0), (0.89, 300.0)]}
    ex.update_book(tk, book)
    print("Book: best YES bid 0.08 (so NO costs 0.92 to take), best NO bid 0.90 x 25")
    r = ex.place(OrderIntent(tk, "no", 0.93, 10, strategy="fade"))
    print("1. post-only NO bid at 0.93 (crosses 0.92):", r)
    r = ex.place(OrderIntent(tk, "no", 0.90, 10, strategy="fade"))
    print("2. post-only NO bid at 0.90, joins 25 ahead:", r)
    oid = r["order_id"]
    t[0] += 60
    print("3. print: taker buys YES at 0.10 x 20 (NO 0.90, at our price):",
          ex.on_trade(tk, 0.10, 20, "yes", t[0]), "queue left", ex.orders[oid].queue_ahead / QTY)
    print("4. print: taker buys YES at 0.10 x 9 more:", ex.on_trade(tk, 0.10, 9, "yes", t[0]))
    print("5. print: taker buys YES at 0.12 x 50 (NO 0.88, through our price):",
          ex.on_trade(tk, 0.12, 50, "yes", t[0]))
    print("6. cancel the now-filled order:", ex.cancel(oid))
    print("7. settle NO:", ex.settle(tk, "no"))
    print("   summary:", ex.summary("fade"))


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi paper exchange")
    p.add_argument("--demo", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("status")
    s.add_argument("--state", required=True)
    s.add_argument("--strategy", default=None)
    args = p.parse_args()
    if args.demo or args.cmd is None:
        run_demo()
        return
    ex = PaperExchange(state_file=args.state)
    strategies = [args.strategy] if args.strategy else sorted(set(ex.cash) | set(ex.positions))
    for st in strategies:
        print(json.dumps(ex.summary(st)))
        for pos in ex.open_positions(st):
            print("  ", json.dumps(pos))


if __name__ == "__main__":
    main()
