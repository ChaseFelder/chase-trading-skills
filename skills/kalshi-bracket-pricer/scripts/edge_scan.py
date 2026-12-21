#!/usr/bin/env python3
"""Model vs market: net edge after fees for every bracket of a live Kalshi event.

For each bracket, with model probability p (bracket_probs.py) and the live
quotes:

  take YES   net = p - yes_ask - taker_fee(yes_ask) / C
  take NO    net = (1 - p) - no_ask - taker_fee(no_ask) / C,   no_ask = 1 - yes_bid
  rest YES   limit = floor((p - theta) x 100) / 100, only if it is below yes_ask
  rest NO    limit = floor((1 - p - theta) x 100) / 100, only if below no_ask

Fees use the series' own fee_type and the CONSERVATIVE cent rounding for a
fill of C contracts (kalshi-execution-stack/kalshi_fees.py). theta is the
prediction-market-strategy gate: 15 points under $2,000 bankroll, 20 at or
above (sizing.theta_for_account), or --theta. A bracket is flagged TAKE only
if net > theta after walking the real order book to C contracts.

`prediction-market-strategy` rates forecast-driven YES entries past theta as
the strategy that works; the NO columns are shown for completeness (a
model-based fade), not as a second validated strategy.

Events closing within --min-minutes (default 30) are refused: KXBTC/KXETH
settle on the 60-second average of the CF Benchmarks index and the spot here
is a Coinbase proxy, so in the last minutes the model's numbers are noise
(a first live run 1 minute before an hourly close "found" 24-point edges).

Nothing is sent. To trade a flag on paper, hand it to the execution stack.

Usage:
    python edge_scan.py --demo
    python edge_scan.py --series KXBTC                       # nearest open event
    python edge_scan.py --event KXBTC-26DEC2117 --vol-source realized --model t
    python edge_scan.py --series KXINX --spot 7480           # vol from VIX
    python edge_scan.py --event KXHIGHNY-26DEC22 --space level --mu 44 --sd 2.5

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SKILLS / "kalshi-history" / "scripts"))
sys.path.insert(0, str(SKILLS / "kalshi-execution-stack" / "scripts"))
sys.path.insert(0, str(SKILLS / "prediction-market-strategy" / "scripts"))

from bracket_probs import (Model, bracket_probs, demo_markets, describe_horizon,  # noqa: E402
                           horizon_years, log_model)
from kalshi_fees import maker_fee, taker_fee  # noqa: E402
from kalshi_public import fp, parse_time  # noqa: E402
from sizing import theta_for_account  # noqa: E402


def _floor_cent(x: float) -> float:
    return math.floor(x * 100 + 1e-9) / 100


def walk_asks(bids_other_side: list[tuple[float, float]], count: float) -> Optional[float]:
    """Average price to BUY `count` contracts of one side, from the OTHER side's
    bids (best first): buying YES lifts NO bids at 1 - no_bid. None if the book
    is too thin."""
    need, cost = count, 0.0
    for price, size in bids_other_side:
        take = min(need, size)
        cost += take * (1.0 - price)
        need -= take
        if need <= 1e-9:
            return cost / count
    return None


def edge_rows(probs: list[dict], quotes: dict, theta: float, count: float,
              fee_type: str = "quadratic", multiplier: float = 1.0) -> list[dict]:
    """quotes: {ticker: (yes_bid, yes_ask)} with None for a missing side."""
    rows = []
    for r in probs:
        p = r["p_model"]
        yb, ya = quotes.get(r["ticker"], (None, None))
        row = dict(r, yes_bid=yb, yes_ask=ya, take_yes=None, take_no=None,
                   rest_yes=None, rest_no=None, flag="")
        if ya is not None:
            row["take_yes"] = p - ya - taker_fee(ya, count, fee_type, multiplier) / count
        if yb is not None:
            no_ask = round(1 - yb, 4)
            row["take_no"] = (1 - p) - no_ask - taker_fee(no_ask, count, fee_type, multiplier) / count
        ly = _floor_cent(p - theta)
        if ly >= 0.01 and (ya is None or ly < ya):
            row["rest_yes"] = ly
            row["rest_yes_fee"] = maker_fee(ly, count, fee_type, multiplier) / count
        ln = _floor_cent(1 - p - theta)
        if ln >= 0.01 and (yb is None or ln < round(1 - yb, 4)):
            row["rest_no"] = ln
        if row["take_yes"] is not None and row["take_yes"] > theta:
            row["flag"] = "TAKE YES"
        elif row["take_no"] is not None and row["take_no"] > theta:
            row["flag"] = "TAKE NO (model fade)"
        rows.append(row)
    return rows


def confirm_with_depth(rows: list[dict], client, theta: float, count: float,
                       fee_type: str, multiplier: float) -> None:
    """Re-price flagged rows by walking the real book to `count` contracts."""
    for r in rows:
        if not r["flag"]:
            continue
        book = client.orderbook(r["ticker"])
        if r["flag"].startswith("TAKE YES"):
            avg, p = walk_asks(book["no"], count), r["p_model"]
        else:
            avg, p = walk_asks(book["yes"], count), 1 - r["p_model"]
        if avg is None:
            r["flag"] += f" -> book too thin for {count:g}"
            continue
        net = p - avg - taker_fee(avg, count, fee_type, multiplier) / count
        r["depth_avg"], r["depth_net"] = round(avg, 4), round(net, 4)
        if net <= theta:
            r["flag"] += f" -> NO after depth (net {net:.3f} at avg {avg:.3f})"


def print_rows(rows: list[dict], theta: float) -> None:
    f = lambda x: "    -" if x is None else f"{x:+.3f}"
    g = lambda x: "   -" if x is None else f"{x:.2f}"
    print(f"theta = {theta:.2f}   (net edges per contract, after the conservative taker fee)")
    print(f"  {'ticker':32} {'p':>6} {'bid':>5} {'ask':>5} {'takeY':>7} {'takeN':>7} "
          f"{'restY':>6} {'restN':>6}  flag")
    for r in rows:
        print(f"  {r['ticker']:32} {r['p_model']:6.3f} {g(r['yes_bid']):>5} {g(r['yes_ask']):>5} "
              f"{f(r['take_yes']):>7} {f(r['take_no']):>7} {g(r['rest_yes']):>6} "
              f"{g(r['rest_no']):>6}  {r['flag']}")


def nearest_event(client, series: str, min_minutes: float) -> str:
    now = datetime.now(timezone.utc)
    best = None
    for m in client.paginate("/markets", "markets", {"series_ticker": series, "status": "open",
                                                     "limit": 1000}):
        t = parse_time(m["close_time"])
        if (t - now).total_seconds() >= min_minutes * 60 and (best is None or t < best[0]):
            best = (t, m["event_ticker"])
    if best is None:
        raise SystemExit(f"no open events in {series} closing at least {min_minutes:g} min from now")
    return best[1]


def main() -> None:
    p = argparse.ArgumentParser(description="Model vs market edge for a Kalshi range event")
    p.add_argument("--event")
    p.add_argument("--series", help="use the series' next event to close")
    p.add_argument("--space", choices=["log", "level"], default="log")
    p.add_argument("--model", choices=["normal", "t"], default="normal")
    p.add_argument("--nu", type=float, default=5.0)
    p.add_argument("--spot", type=float, help="override spot (required for SPX/NDX)")
    p.add_argument("--vol", type=float, help="override annualized vol")
    p.add_argument("--vol-source", choices=["implied", "realized"], default="implied")
    p.add_argument("--mu", type=float)
    p.add_argument("--sd", type=float)
    p.add_argument("--bankroll", type=float, default=1000.0)
    p.add_argument("--theta", type=float, help="override the gate (default by bankroll)")
    p.add_argument("--count", type=float, default=10.0, help="contracts per trade, for fees/depth")
    p.add_argument("--min-minutes", type=float, default=30.0,
                   help="refuse events closing sooner: the settlement average and the spot "
                        "proxy's basis dominate the last minutes")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    theta = args.theta if args.theta is not None else theta_for_account(args.bankroll)

    if args.demo:
        ms = demo_markets()
        probs = bracket_probs(ms, log_model(45500, 0.55, 6 / (365 * 24), "normal"))
        quotes = {"KXBTC-26DEC2117-T43999.99": (0.01, 0.03), "KXBTC-26DEC2117-B44250": (0.05, 0.07),
                  "KXBTC-26DEC2117-B44750": (0.14, 0.17), "KXBTC-26DEC2117-B45250": (0.05, 0.08),
                  "KXBTC-26DEC2117-B45750": (0.30, 0.33), "KXBTC-26DEC2117-B46250": (0.15, 0.18),
                  "KXBTC-26DEC2117-B46750": (0.04, 0.06), "KXBTC-26DEC2117-T46999.99": (0.01, 0.03)}
        print("Demo: BTC 45,500, vol 55%, 6h; B45250 is quoted far below the model")
        print_rows(edge_rows(probs, quotes, theta, args.count), theta)
        return

    from kalshi_public import PublicClient
    from kalshi_fees import series_fee_params
    import vol_inputs as vi
    client = PublicClient()
    if not (args.event or args.series):
        p.error("--event or --series is required (or --demo)")
    event = args.event or nearest_event(client, args.series, args.min_minutes)
    series = event.split("-")[0]
    ms = [m for m in client.event(event)["markets"] if m.get("status") in (None, "active", "open")]
    if not ms:
        raise SystemExit(f"{event}: no open markets")
    settle = max(parse_time(m["close_time"]) for m in ms)
    left = (settle - datetime.now(timezone.utc)).total_seconds() / 60
    if left < args.min_minutes:
        raise SystemExit(f"{event} closes in {left:.1f} min (< --min-minutes {args.min_minutes:g}); "
                         "the model ignores the settlement averaging window and the spot basis")
    fees = series_fee_params(series, client)
    if args.space == "level":
        if args.mu is None or args.sd is None:
            p.error("level space needs --mu and --sd (your forecast)")
        model = Model(args.model, "level", args.mu, args.sd, args.nu)
        src = f"forecast mu {args.mu}, sd {args.sd}"
    else:
        asset = vi.SERIES_ASSET.get(series)
        if asset is None and (args.spot is None or args.vol is None):
            p.error(f"no default inputs for {series}: pass --spot and --vol")
        inp = vi.inputs_for(asset) if asset and (args.spot is None or args.vol is None) else {}
        spot = args.spot if args.spot is not None else inp.get("spot")
        if spot is None:
            p.error(f"{series}: pass --spot ({inp.get('spot_source')})")
        vol = args.vol if args.vol is not None else inp.get(f"{args.vol_source}_vol")
        if vol is None:
            p.error(f"no {args.vol_source} vol for {series}; pass --vol")
        basis = inp.get("basis") or ("equity" if asset in ("SPX", "NDX") else "crypto")
        years = horizon_years(datetime.now(timezone.utc), settle, basis)
        model = log_model(spot, vol, years, args.model, args.nu)
        src = (f"spot {spot:,.2f}, vol {vol:.3f} ({'override' if args.vol else inp.get(args.vol_source + '_source')}), "
               f"horizon {describe_horizon(years, basis)}")
    print(f"{event} settles {settle.isoformat()}  fee {fees['fee_type']} x{fees['fee_multiplier']}")
    print(f"model: {args.model} {args.space}; {src}")
    probs = bracket_probs(ms, model)
    quotes = {}
    for m in ms:
        b, a = fp(m.get("yes_bid_dollars")), fp(m.get("yes_ask_dollars"))
        quotes[m["ticker"]] = (b if b and b > 0 else None, a if a and a < 1 else None)
    rows = edge_rows(probs, quotes, theta, args.count, fees["fee_type"], fees["fee_multiplier"])
    confirm_with_depth(rows, client, theta, args.count, fees["fee_type"], fees["fee_multiplier"])
    print_rows(rows, theta)
    print("Model probabilities are only as good as their calibration: check calibrate.py "
          "before acting on any flag.")


if __name__ == "__main__":
    main()
