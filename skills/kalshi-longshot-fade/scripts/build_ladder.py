#!/usr/bin/env python3
"""Turn a scanned event into post-only NO bids, sized so the event's worst case stays capped.

Price, per candidate bracket (all prices are NO prices; NO = 1 - YES):
  best_no_bid = 1 - yes_ask        (the highest resting NO bid)
  no_ask      = 1 - yes_bid        (buying NO at this price or more TAKES)
  join the best NO bid; improve it by one cent only when the spread is at
  least `improve_min_spread` (we then rest alone at the top, still a maker).
  The bid must stay strictly below no_ask (post-only) and its implied YES
  price (1 - q) must stay inside the band.

Size, per event:
  start from `max_order_notional` dollars per bracket, then scale every rung
  down together until the event's WORST CASE (one held bracket resolves YES,
  every other NO wins) is within `event_loss_cap`. Worst case comes from
  risk-management/scripts/cross_market_exposure.py over resting orders +
  positions already in the event + the new rungs, assuming every rung fills.
  Optional quarter-Kelly cap when you supply a MEASURED YES hit rate for the
  band (from replay_fade.py or paper results); never from a guess.

Usage:
    python build_ladder.py --demo
    python scan_events.py --series KXHIGHNY --json > scan.json
    python build_ladder.py --scan scan.json --budget 1000 --event-risk-pct 0.02

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SKILLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILLS / "risk-management" / "scripts"))
sys.path.insert(0, str(SKILLS / "kalshi-execution-stack" / "scripts"))
from cross_market_exposure import kalshi_event_worst_case  # noqa: E402
from paper_exchange import OrderIntent  # noqa: E402

CENT = 0.01


@dataclass
class LadderConfig:
    band_lo: float = 0.05
    band_hi: float = 0.20
    improve_min_spread: float = 0.03
    max_order_notional: float = 20.0     # dollars per rung before scaling
    max_order_contracts: Optional[float] = None
    event_loss_cap: float = 20.0         # dollars: max loss if the worst bracket hits
    kelly_frac: float = 0.25
    strategy: str = "longshot-fade"


def _c(x: float) -> float:
    return round(x + 1e-9, 2)


def no_bid_price(yes_bid: float, yes_ask: float, cfg: LadderConfig) -> tuple[Optional[float], str]:
    """Pick the NO bid for one bracket. Returns (price, why) or (None, why not)."""
    best_no_bid, no_ask = _c(1 - yes_ask), _c(1 - yes_bid)
    lo_q, hi_q = _c(1 - cfg.band_hi), _c(1 - cfg.band_lo)      # NO prices allowed by the band
    spread = _c(no_ask - best_no_bid)
    q, why = best_no_bid, "join best NO bid"
    if spread >= cfg.improve_min_spread - 1e-9 and _c(q + CENT) < no_ask:
        q, why = _c(q + CENT), f"improve best NO bid by 1c (spread {spread:.2f})"
    if not q < no_ask:
        return None, f"no room to rest below NO ask {no_ask:.2f}"
    if q < lo_q:
        return None, f"NO {q:.2f} below band (YES {1 - q:.2f} > {cfg.band_hi})"
    if q > hi_q:
        return None, f"NO {q:.2f} above band (YES {1 - q:.2f} < {cfg.band_lo})"
    return q, why


def kelly_contracts_no(q: float, p_yes: float, bankroll: float, frac: float) -> float:
    """Fractional Kelly for buying NO at q when YES truly hits with p_yes.
    Win prob p = 1 - p_yes; f* = (p - q) / (1 - q) of bankroll staked; each
    contract stakes q. Returns 0 when there is no edge."""
    p = 1 - p_yes
    if p <= q or not 0 < q < 1:
        return 0.0
    f = (p - q) / (1 - q)
    return frac * f * bankroll / q


def _positions_for(rungs: list[tuple[str, float, float]], existing: list[dict]) -> list[dict]:
    pos = [dict(p) for p in existing]
    for ticker, q, n in rungs:
        if n > 0:
            pos.append({"ticker": ticker, "side": "no", "contracts": n, "price": q})
    return pos


def event_worst_case(rungs, existing) -> float:
    pos = _positions_for(rungs, existing)
    if not pos:
        return 0.0
    return kalshi_event_worst_case(pos, mutually_exclusive=True, covers_all_outcomes=False)[0]


def build_ladder(scan: dict, cfg: LadderConfig, existing: Optional[list[dict]] = None,
                 bankroll: Optional[float] = None, p_yes_by_band: Optional[dict] = None,
                 series: Optional[str] = None) -> dict:
    """scan: one scan_events.EventScan as a dict. existing: positions AND
    resting buys already in this event, as {"ticker","side","contracts","price"}.
    Returns {"intents": [...], "skips": [...], "worst_case": $}."""
    existing = existing or []
    skips, priced = [], []
    for c in scan["candidates"]:
        q, why = no_bid_price(c["yes_bid"], c["yes_ask"], cfg)
        if q is None:
            skips.append((c["ticker"], why))
            continue
        base = math.floor(cfg.max_order_notional / q)
        if cfg.max_order_contracts is not None:
            base = min(base, int(cfg.max_order_contracts))
        if p_yes_by_band is not None and bankroll is not None:
            band = f"{cfg.band_lo:.2f}-{cfg.band_hi:.2f}"
            p_yes = p_yes_by_band.get(band)
            if p_yes is None:
                skips.append((c["ticker"], f"no measured hit rate for band {band}"))
                continue
            k = math.floor(kelly_contracts_no(q, p_yes, bankroll, cfg.kelly_frac))
            if k < 1:
                skips.append((c["ticker"], f"Kelly says no edge at NO {q:.2f} with p_yes {p_yes:.3f}"))
                continue
            base = min(base, k)
        if base < 1:
            skips.append((c["ticker"], "max_order_notional buys less than one contract"))
            continue
        priced.append((c["ticker"], q, base, why))

    def rungs_at(scale: float):
        return [(t, q, math.floor(base * scale)) for t, q, base, _ in priced]

    if not priced:
        return {"intents": [], "skips": skips, "worst_case": event_worst_case([], existing)}
    if event_worst_case([], existing) > cfg.event_loss_cap:
        skips += [(t, "event already at its loss cap") for t, *_ in priced]
        return {"intents": [], "skips": skips, "worst_case": event_worst_case([], existing)}
    lo, hi = 0.0, 1.0
    if event_worst_case(rungs_at(1.0), existing) > cfg.event_loss_cap:
        for _ in range(40):                       # binary search on a common scale
            mid = (lo + hi) / 2
            if event_worst_case(rungs_at(mid), existing) <= cfg.event_loss_cap:
                lo = mid
            else:
                hi = mid
        scale = lo
    else:
        scale = 1.0
    rungs = rungs_at(scale)
    # integer flooring can leave every rung at 0 while one contract would fit
    if all(n == 0 for _, _, n in rungs):
        rungs = []
        for t, q, base, _ in sorted(priced, key=lambda x: x[1]):    # least loss per contract first
            trial = rungs + [(t, q, 1)]
            if event_worst_case(trial, existing) <= cfg.event_loss_cap:
                rungs = trial
    why_by_ticker = {t: why for t, _, _, why in priced}
    intents = []
    for t, q, n in rungs:
        if n < 1:
            skips.append((t, "scaled to zero by the event loss cap"))
            continue
        intents.append(OrderIntent(t, "no", q, float(n), strategy=cfg.strategy, post_only=True,
                                   series=series or t.split("-")[0],
                                   reason=f"{why_by_ticker[t]}; YES implied {1 - q:.2f}"))
    return {"intents": intents, "skips": skips,
            "worst_case": round(event_worst_case([(i.ticker, i.price, i.count) for i in intents],
                                                 existing), 4)}


def run_demo() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from scan_events import ScanConfig, demo_event, scan_event
    from datetime import datetime, timezone
    from dataclasses import asdict as _a
    ev, ms = demo_event()
    scan = _a(scan_event(ev, ms, datetime(2026, 12, 22, 12, tzinfo=timezone.utc), ScanConfig()))
    for cap in (20.0, 5.0):
        cfg = LadderConfig(event_loss_cap=cap)
        out = build_ladder(scan, cfg)
        print(f"\nevent loss cap ${cap:.0f}: worst case ${out['worst_case']:.2f}")
        for i in out["intents"]:
            print(f"  BUY NO {i.count:>4.0f} x {i.ticker} @ {i.price:.2f}  ({i.reason})")
        for t, why in out["skips"]:
            print(f"  skip {t}: {why}")


def main() -> None:
    p = argparse.ArgumentParser(description="Build post-only NO ladders from a scan")
    p.add_argument("--scan", help="scan_events.py --json output")
    p.add_argument("--budget", type=float, default=1000.0)
    p.add_argument("--event-risk-pct", type=float, default=0.02)
    p.add_argument("--max-order-notional", type=float, default=20.0)
    p.add_argument("--band", nargs=2, type=float, default=[0.05, 0.20])
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo or not args.scan:
        run_demo()
        return
    cfg = LadderConfig(band_lo=args.band[0], band_hi=args.band[1],
                       max_order_notional=args.max_order_notional,
                       event_loss_cap=args.event_risk_pct * args.budget)
    for scan in json.load(open(args.scan)):
        if not scan["selected"]:
            continue
        out = build_ladder(scan, cfg)
        print(f"{scan['event']}: worst case ${out['worst_case']:.2f}")
        for i in out["intents"]:
            print(f"  BUY NO {i.count:.0f} x {i.ticker} @ {i.price:.2f}  ({i.reason})")
        for t, why in out["skips"]:
            print(f"  skip {t}: {why}")


if __name__ == "__main__":
    main()
