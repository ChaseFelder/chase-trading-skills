#!/usr/bin/env python3
"""The longshot fade as a runnable strategy (paper by default).

`LongshotFade.plan()` is the plug-in a scheduler calls (bot-runtime in wave 2
imports it): given fresh scans, this strategy's resting orders and its
positions, it returns orders to place, orders to cancel (with reasons) and
everything skipped (with reasons). It never talks to a venue itself.

Rules
  - brackets with YES mid in the band ($0.05-$0.20), partition events only
  - post-only NO bids, always (a bid must never silently become a taker trade)
  - each event's worst case capped (build_ladder.py, via cross_market_exposure)
  - pull every bid `pull_minutes` before the event closes
  - requote: cancel and re-place when the wanted price moves, cancel when a
    bracket leaves the band; one variable at a time, no amend
  - many events per day for diversification: the scan covers every listed
    series; the cap is per event, so no single event can sink the book

`run` wires it to the execution stack: PaperExchange + RestFeed + Executor
with the safety rails. Each cycle: settle and fill from the live tape, scan,
plan, cancel, place.

Usage:
    python fade_strategy.py --demo
    python fade_strategy.py run --series KXHIGHNY KXHIGHCHI KXHIGHMIA KXINX KXNASDAQ100 \
        --budget 1000 --dir paper/fade --interval 60

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SKILLS / "kalshi-execution-stack" / "scripts"))
sys.path.insert(0, str(SKILLS / "kalshi-history" / "scripts"))

from build_ladder import LadderConfig, build_ladder, no_bid_price  # noqa: E402
from scan_events import ScanConfig, scan_series  # noqa: E402
from paper_exchange import PX, QTY, PaperExchange  # noqa: E402


@dataclass
class FadeConfig:
    scan: ScanConfig = field(default_factory=ScanConfig)
    ladder: LadderConfig = field(default_factory=LadderConfig)
    pull_minutes: float = 30.0


class LongshotFade:
    def __init__(self, cfg: Optional[FadeConfig] = None):
        self.cfg = cfg or FadeConfig()
        self.cfg.ladder.band_lo, self.cfg.ladder.band_hi = self.cfg.scan.band_lo, self.cfg.scan.band_hi

    def plan(self, scans: list[dict], resting: list[dict], positions: list[dict],
             now: Optional[datetime] = None) -> dict:
        """scans: EventScan dicts. resting: this strategy's resting orders as
        {"order_id","ticker","side","price","remaining"} (dollars, contracts).
        positions: {"ticker","side","contracts","price"}. Returns
        {"place": [OrderIntent], "cancel": [(order_id, reason)], "skips": [(who, reason)]}."""
        now = now or datetime.now(timezone.utc)
        place, cancel, skips = [], [], []
        by_event_rest: dict[str, list[dict]] = {}
        for o in resting:
            by_event_rest.setdefault(o["ticker"].rsplit("-", 1)[0], []).append(o)
        scanned = {s["event"]: s for s in scans}

        # 1. orders on events that are closing, gone, or no longer selected
        for ev, orders in by_event_rest.items():
            s = scanned.get(ev)
            if s is None:
                cancel += [(o["order_id"], "event no longer listed as open") for o in orders]
                continue
            if s["hours_to_close"] * 60 <= self.cfg.pull_minutes:
                cancel += [(o["order_id"], f"pull: {s['hours_to_close'] * 60:.0f} min to close")
                           for o in orders]

        cancelled = {oid for oid, _ in cancel}
        for s in scans:
            ev = s["event"]
            skips += s["skips"]
            if not s["selected"] or s["hours_to_close"] * 60 <= self.cfg.pull_minutes:
                for o in by_event_rest.get(ev, []):
                    if o["order_id"] not in cancelled:
                        cancel.append((o["order_id"], "event not selected this cycle"))
                        cancelled.add(o["order_id"])
                continue
            cands = {c["ticker"]: c for c in s["candidates"]}
            kept = []
            for o in by_event_rest.get(ev, []):
                if o["order_id"] in cancelled:
                    continue
                c = cands.get(o["ticker"])
                if c is None:
                    cancel.append((o["order_id"], "bracket left the band"))
                    continue
                want, why = no_bid_price(c["yes_bid"], c["yes_ask"], self.cfg.ladder)
                if want is None:
                    cancel.append((o["order_id"], f"requote impossible: {why}"))
                elif abs(want - o["price"]) > 1e-9:
                    cancel.append((o["order_id"], f"requote {o['price']:.2f} -> {want:.2f}"))
                else:
                    kept.append(o)
            kept_tickers = {o["ticker"] for o in kept}
            todo = dict(s, candidates=[c for t, c in cands.items() if t not in kept_tickers])
            existing = [p for p in positions if p["ticker"].rsplit("-", 1)[0] == ev] + \
                       [{"ticker": o["ticker"], "side": o["side"], "contracts": o["remaining"],
                         "price": o["price"]} for o in kept]
            out = build_ladder(todo, self.cfg.ladder, existing=existing, series=s["series"])
            place += out["intents"]
            skips += out["skips"]
        return {"place": place, "cancel": cancel, "skips": skips}


# ── wiring to the execution stack ───────────────────────────────────
def resting_view(ex: PaperExchange, strategy: str) -> list[dict]:
    return [{"order_id": o.order_id, "ticker": o.ticker, "side": o.side, "price": o.price / PX,
             "remaining": o.remaining / QTY} for o in ex.resting_orders(strategy)]


def paper_equity(ex: PaperExchange, strategy: str) -> float:
    """Cash plus open positions at cost (no mark-to-market: conservative for
    a NO book, whose positions only gain value as the event approaches close)."""
    return ex.summary(strategy)["cash"] + sum(p["contracts"] * p["price"] + p["fees"]
                                               for p in ex.open_positions(strategy))


def run(args) -> None:
    from executor import Executor
    from kalshi_fees import series_fee_params
    from paper_feed import RestFeed
    from safety_rails import RailConfig, SafetyRails
    from kalshi_public import PublicClient

    d = Path(args.dir)
    d.mkdir(parents=True, exist_ok=True)
    client = PublicClient()
    ex = PaperExchange(state_file=str(d / "state.json"), ledger_file=str(d / "ledger.jsonl"),
                       starting_cash=args.budget,
                       fee_params=lambda s: series_fee_params(s, client))
    feed = RestFeed(ex, client=client)
    rails = SafetyRails(RailConfig(budget=args.budget, max_loss=args.max_loss or 0.15 * args.budget,
                                   max_order_notional=args.max_order_notional,
                                   halt_file=str(d / "HALT"), state_file=str(d / "rails.json"),
                                   ledger_file=str(d / "rails.jsonl")))
    exe = Executor(ex, rails)
    cfg = FadeConfig(ScanConfig(args.band[0], args.band[1], args.min_hours, args.max_hours),
                     LadderConfig(max_order_notional=args.max_order_notional,
                                  event_loss_cap=args.event_risk_pct * args.budget,
                                  strategy=args.strategy))
    strat = LongshotFade(cfg)
    log = open(d / "decisions.jsonl", "a")
    while True:
        step = feed.step()
        scans = [asdict(s) for s in scan_series(client, args.series, cfg.scan)]
        plan = strat.plan(scans, resting_view(ex, args.strategy), ex.open_positions(args.strategy))
        for oid, why in plan["cancel"]:
            r = ex.cancel(oid)
            log.write(json.dumps({"ts": time.time(), "cancel": oid, "why": why, "result": r}) + "\n")
        feed.watch([i.ticker for i in plan["place"]])
        feed.refresh_books([i.ticker for i in plan["place"]] or None)
        results = exe.submit(plan["place"], equity=paper_equity(ex, args.strategy))
        for i, r in zip(plan["place"], results):
            log.write(json.dumps({"ts": time.time(), "place": asdict(i), "result": r}) + "\n")
        for who, why in plan["skips"]:
            log.write(json.dumps({"ts": time.time(), "skip": who, "why": why}) + "\n")
        log.flush()
        ex.save()
        placed = sum(1 for r in results if r.get("status") == "resting")
        print(f"{time.strftime('%H:%M:%S')} prints {step['prints_applied']} settled "
              f"{len(step['settled'])} | cancel {len(plan['cancel'])} place {placed}/"
              f"{len(plan['place'])} | {ex.summary(args.strategy)}", flush=True)
        if args.once:
            return
        time.sleep(args.interval)


def run_demo() -> None:
    from scan_events import demo_event, scan_event
    ev, ms = demo_event()
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    strat = LongshotFade(FadeConfig(ladder=LadderConfig(event_loss_cap=10.0)))
    scans = [asdict(scan_event(ev, ms, now, strat.cfg.scan))]
    p1 = strat.plan(scans, [], [], now)
    print("Cycle 1 (nothing resting):")
    for i in p1["place"]:
        print(f"  place BUY NO {i.count:.0f} x {i.ticker} @ {i.price:.2f}")
    resting = [{"order_id": f"P{k}", "ticker": i.ticker, "side": "no", "price": i.price,
                "remaining": i.count} for k, i in enumerate(p1["place"])]
    ms[1]["yes_bid_dollars"], ms[1]["yes_ask_dollars"] = "0.15", "0.17"   # B40.5 repriced
    ms[4]["yes_bid_dollars"], ms[4]["yes_ask_dollars"] = "0.25", "0.28"   # B46.5 left the band
    scans = [asdict(scan_event(ev, ms, now, strat.cfg.scan))]
    p2 = strat.plan(scans, resting, [], now)
    print("Cycle 2 (B40.5 repriced, B46.5 left the band):")
    for oid, why in p2["cancel"]:
        print(f"  cancel {oid}: {why}")
    for i in p2["place"]:
        print(f"  place BUY NO {i.count:.0f} x {i.ticker} @ {i.price:.2f}")
    late = datetime(2026, 12, 23, 4, 40, tzinfo=timezone.utc)
    p3 = strat.plan([asdict(scan_event(ev, ms, late, strat.cfg.scan))], resting, [], late)
    print("Cycle 3 (19 minutes to close):", [why for _, why in p3["cancel"]])


def main() -> None:
    p = argparse.ArgumentParser(description="Kalshi longshot fade (paper)")
    p.add_argument("--demo", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="paper-trade on live public data")
    r.add_argument("--series", nargs="+", required=True)
    r.add_argument("--budget", type=float, default=1000.0)
    r.add_argument("--max-loss", type=float, default=None, help="rails max_loss (default 15%% of budget)")
    r.add_argument("--event-risk-pct", type=float, default=0.02)
    r.add_argument("--max-order-notional", type=float, default=20.0)
    r.add_argument("--band", nargs=2, type=float, default=[0.05, 0.20])
    r.add_argument("--min-hours", type=float, default=1.0)
    r.add_argument("--max-hours", type=float, default=48.0)
    r.add_argument("--strategy", default="longshot-fade")
    r.add_argument("--dir", default="paper/fade")
    r.add_argument("--interval", type=float, default=60.0)
    r.add_argument("--once", action="store_true")
    args = p.parse_args()
    if args.demo or args.cmd is None:
        run_demo()
    else:
        run(args)


if __name__ == "__main__":
    main()
