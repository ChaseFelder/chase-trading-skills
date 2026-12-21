#!/usr/bin/env python3
"""Kalshi trading fees, from each series' own fee settings.

Every series carries `fee_type` and `fee_multiplier` (GET /series/{ticker}).
The API reference (2026-12-21) defines the types against Kalshi's fee
schedule:

  quadratic                         General Trading Fees Table, takers only
  quadratic_with_maker_fees         same, plus maker fees at 0.25 x the taker formula
  quadratic_with_combo_maker_fees   maker multiplier 0.5 instead of 0.25 (combos)
  flat                              Specific Trading Fees Table (not modelled here)

General trading fee, per fill of C contracts at price P (dollars):

    fee = round_up(0.07 x fee_multiplier x C x P x (1 - P))

Maker fee where it applies: the same with 0.25 (or 0.5) in front.

Rounding. The published schedule rounds the fee up to the next cent. In
practice Kalshi computes the trade fee to $0.000001 and aligns balances to
$0.0001 for direct members (accounts opened on kalshi.com) or $0.01 for
non-direct members, with a per-order accumulator that rebates over-rounding
(docs.kalshi.com/getting_started/fee_rounding). kalshi-stack's audit of
2,000 real fills found ceil-to-$0.0001 matched 94% of fills and ceil-to-cent
overcharged 3.6x in aggregate. So:

  precision=0.0001  realistic accounting for a direct member (paper fills)
  precision=0.01    conservative bound (edge gates; non-direct members)

Fees are charged at fill time. Settlement itself carries no fee.

On 2026-12-21 KXBTC, KXETH, KXINX, KXNASDAQ100 and KXHIGHNY were all
`quadratic` with multiplier 1: takers pay, makers pay nothing. Read the
series again before trusting that; Kalshi schedules fee changes
(GET /series/fee_changes).

Usage:
    python kalshi_fees.py --demo
    python kalshi_fees.py --series KXHIGHNY --price 0.90 --count 10

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

TAKER_RATE = 0.07
MAKER_SHARE = {"quadratic": 0.0, "quadratic_with_maker_fees": 0.25,
               "quadratic_with_combo_maker_fees": 0.5}
DIRECT, CONSERVATIVE = 0.0001, 0.01


def _round_up(x: float, precision: float) -> float:
    if x <= 0:
        return 0.0
    # small epsilon keeps exact boundaries (100 @ $0.50 = $1.7500) from
    # ceiling up on floating-point noise
    return math.ceil(x / precision - 1e-9) * precision


def _check(fee_type: str) -> None:
    if fee_type not in MAKER_SHARE:
        raise ValueError(f"fee_type {fee_type!r} is not modelled (flat fees use the "
                         f"Specific Trading Fees Table; read it before trading that series)")


def raw_quadratic(price: float, count: float, multiplier: float = 1.0) -> float:
    if not 0.0 <= price <= 1.0:
        raise ValueError("price is in dollars, 0-1")
    return TAKER_RATE * multiplier * count * price * (1.0 - price)


def taker_fee(price: float, count: float, fee_type: str = "quadratic",
              multiplier: float = 1.0, precision: float = CONSERVATIVE) -> float:
    """Fee in dollars for taking `count` contracts at `price` in one fill."""
    _check(fee_type)
    return round(_round_up(raw_quadratic(price, count, multiplier), precision), 6)


def maker_fee(price: float, count: float, fee_type: str = "quadratic",
              multiplier: float = 1.0, precision: float = CONSERVATIVE) -> float:
    """Fee in dollars when a resting order is filled. 0 for `quadratic` series."""
    _check(fee_type)
    share = MAKER_SHARE[fee_type]
    if share == 0:
        return 0.0
    return round(_round_up(share * raw_quadratic(price, count, multiplier), precision), 6)


def fill_fee(price: float, count: float, is_taker: bool, fee_type: str = "quadratic",
             multiplier: float = 1.0, precision: float = CONSERVATIVE) -> float:
    f = taker_fee if is_taker else maker_fee
    return f(price, count, fee_type, multiplier, precision)


def series_fee_params(series_ticker: str, client=None) -> dict:
    """Fetch {"fee_type", "fee_multiplier"} for a series from the public API."""
    if client is None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "kalshi-history" / "scripts"))
        from kalshi_public import PublicClient
        client = PublicClient()
    s = client.series(series_ticker)
    return {"fee_type": s["fee_type"], "fee_multiplier": float(s.get("fee_multiplier") or 1.0)}


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi fee calculator")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--series")
    p.add_argument("--fee-type", default="quadratic", choices=sorted(MAKER_SHARE))
    p.add_argument("--multiplier", type=float, default=1.0)
    p.add_argument("--price", type=float, default=0.5)
    p.add_argument("--count", type=float, default=1.0)
    args = p.parse_args()
    if args.demo or not (args.series or args.price):
        print("Taker fee, quadratic x1, by price (1 and 100 contracts):")
        print("  price   1 @ cent   1 @ $0.0001   100 @ cent")
        for pr in (0.01, 0.05, 0.10, 0.20, 0.50, 0.80, 0.90, 0.95):
            print(f"  {pr:.2f}    {taker_fee(pr, 1):.4f}     {taker_fee(pr, 1, precision=DIRECT):.4f}"
                  f"        {taker_fee(pr, 100):.2f}")
        print("Maker fee on a quadratic series: 0. With maker fees (0.25x): "
              f"100 @ 0.50 -> {maker_fee(0.5, 100, 'quadratic_with_maker_fees'):.4f}")
        return
    ft, mult = args.fee_type, args.multiplier
    if args.series:
        params = series_fee_params(args.series)
        ft, mult = params["fee_type"], params["fee_multiplier"]
        print(f"{args.series}: fee_type={ft} fee_multiplier={mult}")
    for prec, name in ((CONSERVATIVE, "cent"), (DIRECT, "$0.0001")):
        print(f"{name:>8}: taker {taker_fee(args.price, args.count, ft, mult, prec):.4f}  "
              f"maker {maker_fee(args.price, args.count, ft, mult, prec):.4f}")


if __name__ == "__main__":
    main()
