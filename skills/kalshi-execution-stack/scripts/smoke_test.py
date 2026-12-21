#!/usr/bin/env python3
"""Prove the live order path with one 1-contract round trip. Total risk: $0.01.

The rule from prediction-market-live-ops: before any strategy trades live,
place one real order, confirm it rests, cancel it, confirm it is gone. Paper
trading cannot exercise the venue's routing (shards, auth, schema); this does.

Steps (each must pass):
  1. place   BUY YES 1 @ $0.01, post-only, GTC on --ticker
             (post-only: rejected rather than ever taking liquidity)
  2. verify  GET the order: status "resting", remaining 1
  3. cancel  DELETE with market_ticker (auto-routes to the right shard):
             outcome must be "cancelled", not "already_gone" or "failed"
  4. verify  GET the order: status "canceled"

If the 1-cent bid fills before the cancel (someone sells YES at 1 cent), you
own one YES contract that cost $0.01; step 3 then reports already_gone/filled
and the test fails honestly. Pick a liquid market where YES trades well above
1 cent.

DRY RUN by default: prints the exact requests. Live needs --live, the
environment KALSHI_ALLOW_LIVE=1, KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH,
and typing the ticker at the prompt.

Usage:
    python smoke_test.py --ticker KXHIGHNY-26DEC22-B44.5            # dry run
    KALSHI_ALLOW_LIVE=1 python smoke_test.py --ticker ... --live     # real, $0.01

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


def run(venue: LiveVenue, ticker: str, wait: float = 1.0) -> dict:
    steps = []
    intent = OrderIntent(ticker, "yes", 0.01, 1, strategy="smoke", post_only=True,
                         client_order_id=f"smoke-{int(time.time())}")
    placed = venue.place(intent)
    steps.append(("place", placed))
    if venue.dry_run:
        venue._tickers["DRYRUN"] = ticker
        steps.append(("verify_resting", {"request": {"method": "GET",
                                                     "path": "/trade-api/v2/portfolio/orders/{order_id}"}}))
        steps.append(("cancel", venue.cancel("DRYRUN", ticker)))
        steps.append(("verify_gone", {"request": {"method": "GET",
                                                  "path": "/trade-api/v2/portfolio/orders/{order_id}"}}))
        return {"result": "DRY_RUN", "steps": steps}
    if placed.get("status") != "resting":
        return {"result": "FAIL", "failed_at": "place", "steps": steps}
    oid = placed["order_id"]
    time.sleep(wait)
    s, body = venue.get_order(oid)
    o = body.get("order", {})
    steps.append(("verify_resting", {"http": s, "status": o.get("status"),
                                     "remaining": o.get("remaining_count_fp")}))
    if s != 200 or o.get("status") != "resting":
        venue.cancel(oid, ticker)
        return {"result": "FAIL", "failed_at": "verify_resting", "steps": steps}
    c = venue.cancel(oid, ticker)
    steps.append(("cancel", c))
    if c.get("outcome") != "cancelled":
        return {"result": "FAIL", "failed_at": "cancel", "steps": steps}
    time.sleep(wait)
    s, body = venue.get_order(oid)
    st = body.get("order", {}).get("status")
    steps.append(("verify_gone", {"http": s, "status": st}))
    if st != "canceled":
        return {"result": "FAIL", "failed_at": "verify_gone", "steps": steps}
    return {"result": "PASS", "order_id": oid, "steps": steps}


def main() -> None:
    p = argparse.ArgumentParser(description="1-lot live round trip ($0.01 risk)")
    p.add_argument("--ticker", default="KXHIGHNY-26DEC22-B44.5")
    p.add_argument("--live", action="store_true", help="send real requests (see gates above)")
    p.add_argument("--demo", action="store_true", help="dry run (the default)")
    args = p.parse_args()
    if args.live and not args.demo:
        print(f"LIVE: this places a real 1-contract YES bid at $0.01 on {args.ticker}, then cancels it.")
        if input("Type the ticker to confirm: ").strip() != args.ticker:
            sys.exit("not confirmed; nothing sent")
        venue = LiveVenue.from_env(dry_run=False)
    else:
        venue = LiveVenue(dry_run=True)
    out = run(venue, args.ticker)
    print(json.dumps(out, indent=2, default=str))
    sys.exit(0 if out["result"] in ("PASS", "DRY_RUN") else 1)


if __name__ == "__main__":
    main()
