#!/usr/bin/env python3
"""One order path for every Kalshi strategy, paper or live, with the rails in front.

Strategies hand order intents to an Executor; the Executor:

  1. asks the safety rails (prediction-market-live-ops/scripts/safety_rails.py)
     before every batch: halt file, loss breakers, equity floor. HALT or
     STAND_DOWN cancels every resting order first (truthfully), and nothing
     new is placed unless the decision is ALLOW.
  2. checks each order against the rails' per-order and per-market caps
     (exposure = resting orders + positions in that market, in dollars).
  3. optionally checks it against the one-budget exposure model
     (risk-management/scripts/cross_market_exposure.py): an event's worst
     case after the trade must stay within its caps.
  4. places it on the venue: PaperExchange (paper_exchange.py) or
     LiveVenue (kalshi_live.py). Same intents, same results shape, so
     going from paper to live is a configuration change.

Every decision is printed into the venue's ledger by the venue itself; the
Executor returns a result per intent so the strategy can log why an order
did not go out.

Usage:
    python executor.py --demo

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SKILLS / "prediction-market-live-ops" / "scripts"))
sys.path.insert(0, str(SKILLS / "risk-management" / "scripts"))

from paper_exchange import OrderIntent, PaperExchange  # noqa: E402
from safety_rails import RailConfig, SafetyRails  # noqa: E402
import cross_market_exposure as cme  # noqa: E402


class Executor:
    def __init__(self, venue, rails: Optional[SafetyRails] = None,
                 portfolio: Optional[Callable[[], dict]] = None,
                 limits: Optional[dict] = None):
        """venue: PaperExchange or LiveVenue. portfolio: callable returning the
        cross_market_exposure input dict (budget, allocations, events,
        positions) for the WHOLE book, used for the pre-trade check."""
        self.venue = venue
        self.rails = rails
        self.portfolio = portfolio
        self.limits = limits or cme.DEFAULT_LIMITS

    def _market_exposure(self, ticker: str) -> float:
        """Dollars at risk in one market now: positions plus resting buys."""
        total = 0.0
        for o in self.venue.resting_orders():
            if o.ticker == ticker:
                total += o.price / 10_000 * o.remaining / 100
        for strat_positions in getattr(self.venue, "positions", {}).values():
            for pos in strat_positions.values():
                if pos.ticker == ticker:
                    total += (pos.cost + pos.fees) / 10_000
        return total

    def pre_batch(self, equity: Optional[float]) -> tuple[bool, list[str]]:
        if self.rails is None:
            return True, []
        d = self.rails.pre_batch(equity)
        if d.cancel_all:
            results = self.venue.cancel_all()
            bad = [r for r in results if r.get("outcome") not in ("cancelled", "already_gone")]
            if bad:
                return False, [f"cancel-all incomplete: {bad}"] + d.reasons
        return d.allow_new, d.reasons

    def submit(self, intents: list[OrderIntent], equity: Optional[float] = None) -> list[dict]:
        ok, reasons = self.pre_batch(equity)
        if not ok:
            return [{"status": "blocked", "ticker": i.ticker, "reason": "; ".join(reasons)}
                    for i in intents]
        out = []
        for intent in intents:
            notional = intent.price * intent.count
            if self.rails is not None:
                after = self._market_exposure(intent.ticker) + notional
                good, problems = self.rails.check_order(intent.ticker, intent.count, notional, after)
                if not good:
                    out.append({"status": "blocked", "ticker": intent.ticker,
                                "reason": "; ".join(problems)})
                    continue
            if self.portfolio is not None:
                pf = self.portfolio()
                new = {"market": "kalshi", "event": intent.ticker.rsplit("-", 1)[0],
                       "ticker": intent.ticker, "side": intent.side,
                       "contracts": intent.count, "price": intent.price}
                good, problems = cme.check_new_position(pf, new, self.limits)
                if not good:
                    out.append({"status": "blocked", "ticker": intent.ticker,
                                "reason": "; ".join(problems)})
                    continue
            r = self.venue.place(intent)
            r.setdefault("ticker", intent.ticker)
            out.append(r)
        return out


def run_demo() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="executor_demo_"))
    venue = PaperExchange(starting_cash=1000.0)
    rails = SafetyRails(RailConfig(budget=1000, max_loss=200, max_order_notional=20,
                                   max_market_notional=30, halt_file=str(tmp / "HALT"),
                                   state_file=str(tmp / "rails.json"),
                                   ledger_file=str(tmp / "rails.jsonl")))
    ex = Executor(venue, rails)
    tk = "KXHIGHNY-26DEC21-B44.5"
    venue.update_book(tk, {"yes": [(0.08, 40.0)], "no": [(0.90, 25.0)]})
    print("1:", ex.submit([OrderIntent(tk, "no", 0.90, 20, "fade")], equity=1000))
    print("2 (order > $20 cap):", ex.submit([OrderIntent(tk, "no", 0.90, 30, "fade")], equity=1000))
    print("3 (market cap $30):", ex.submit([OrderIntent(tk, "no", 0.89, 15, "fade")], equity=1000))
    (tmp / "HALT").write_text("operator stop\n")
    print("4 (halt file):", ex.submit([OrderIntent(tk, "no", 0.88, 1, "fade")], equity=1000))
    print("   resting after halt:", len(venue.resting_orders()))


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi executor (rails + venue)")
    p.add_argument("--demo", action="store_true")
    p.parse_args()
    run_demo()


if __name__ == "__main__":
    main()
