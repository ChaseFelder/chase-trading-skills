#!/usr/bin/env python3
"""Measure your real Kalshi write rate limit instead of trusting the tier table.

The live campaign behind prediction-market-live-ops found advertised budgets
and effective per-order costs 10x apart. This probe:

  1. reads GET /account/limits (your tier, read and write refill rates and
     bucket sizes), and GET /account/endpoint_costs (non-default costs)
  2. optionally (--burst) fires bursts of post-only 1-contract YES bids at
     $0.01 (sizes 10, 20, 30, 40 by default), records the first 429 in each
     burst and the X-RateLimit-* headers, then cancels every order it
     placed, truthfully, and lists any that could not be cancelled

Risk: every dust order could fill at $0.01 if someone sells YES at 1 cent.
Worst case = number of orders x $0.01. Use a liquid market where YES trades
well above 1 cent.

DRY RUN by default. Live needs --live, KALSHI_ALLOW_LIVE=1, keys in the
environment, and typing the ticker at the prompt.

Usage:
    python rate_probe.py                                   # dry run: plan only
    python rate_probe.py --demo                            # same
    KALSHI_ALLOW_LIVE=1 python rate_probe.py --live        # limits only
    KALSHI_ALLOW_LIVE=1 python rate_probe.py --live --burst --ticker KXHIGHNY-26DEC22-B44.5

Dependencies: Python 3.9+, `cryptography`.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_live import LiveVenue  # noqa: E402
from paper_exchange import OrderIntent  # noqa: E402


def read_limits(venue: LiveVenue) -> dict:
    s1, limits = venue._request("GET", "/account/limits")
    s2, costs = venue._request("GET", "/account/endpoint_costs")
    return {"limits": limits, "endpoint_costs": costs, "http": [s1, s2]}


def burst(venue: LiveVenue, ticker: str, size: int) -> dict:
    placed, first_429, t0 = [], None, time.time()
    for i in range(size):
        r = venue.place(OrderIntent(ticker, "yes", 0.01, 1, strategy="rateprobe", post_only=True,
                                    client_order_id=f"rp-{int(t0)}-{size}-{i}"))
        if r.get("status") == "rejected" and r.get("http") == 429 and first_429 is None:
            first_429 = i
        if r.get("order_id"):
            placed.append(r["order_id"])
    elapsed = time.time() - t0
    cancels = [venue.cancel(oid, ticker) for oid in placed]
    stuck = [c for c in cancels if c.get("outcome") == "failed"]
    return {"size": size, "accepted": len(placed), "first_429_at": first_429,
            "seconds": round(elapsed, 3), "cancel_failures": stuck}


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi rate-limit probe (dry run by default)")
    p.add_argument("--live", action="store_true")
    p.add_argument("--demo", action="store_true", help="same as the default dry run (plan only)")
    p.add_argument("--burst", action="store_true", help="also run dust-order bursts")
    p.add_argument("--ticker", default="KXHIGHNY-26DEC22-B44.5")
    p.add_argument("--sizes", type=int, nargs="+", default=[10, 20, 30, 40])
    p.add_argument("--pause", type=float, default=5.0, help="seconds between bursts (bucket refill)")
    args = p.parse_args()

    if args.demo or not args.live:
        n = sum(args.sizes)
        print("DRY RUN. Plan:")
        print("  GET /trade-api/v2/account/limits, GET /trade-api/v2/account/endpoint_costs")
        if args.burst:
            print(f"  bursts {args.sizes} of post-only YES 1 @ $0.01 on {args.ticker}, "
                  f"{args.pause}s apart, each followed by routed cancels")
            print(f"  worst case if every dust bid filled: ${n * 0.01:.2f}")
        return
    if args.burst:
        print(f"LIVE: up to {sum(args.sizes)} real dust orders on {args.ticker} (worst case "
              f"${sum(args.sizes) * 0.01:.2f}).")
        if input("Type the ticker to confirm: ").strip() != args.ticker:
            sys.exit("not confirmed; nothing sent")
    venue = LiveVenue.from_env(dry_run=False)
    print(json.dumps(read_limits(venue), indent=2))
    if args.burst:
        for size in args.sizes:
            print(json.dumps(burst(venue, args.ticker, size)))
            time.sleep(args.pause)


if __name__ == "__main__":
    main()
