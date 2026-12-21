#!/usr/bin/env python3
"""Find Kalshi range events with longshot brackets worth fading, and log every skip.

For each open event in the given series:
  - the brackets must form a partition (exactly one can resolve YES); "above
    X" ladders are skipped, because NO bids on nested thresholds are not
    diversified the way bracket NOs are
  - time to close must sit inside [min_hours, max_hours]
  - candidate brackets: YES quoted (a YES bid exists) and YES mid inside the
    band [band_lo, band_hi] (default $0.05 to $0.20, the plugin's evidence band)
  - optional: event overround (sum of YES mids) at least `min_overround`

Every event and bracket that is NOT selected gets a reason, so a quiet day is
explainable.

Usage:
    python scan_events.py --series KXHIGHNY KXHIGHCHI KXINX
    python scan_events.py --series KXHIGHNY --band 0.05 0.20 --min-hours 2 --json
    python scan_events.py --demo

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "kalshi-history" / "scripts"))
from kalshi_public import PublicClient, event_partition, fp, parse_time  # noqa: E402


@dataclass
class ScanConfig:
    band_lo: float = 0.05
    band_hi: float = 0.20
    min_hours: float = 1.0          # do not start new bids this close to the close
    max_hours: float = 48.0
    min_overround: Optional[float] = None


@dataclass
class Bracket:
    ticker: str
    yes_bid: Optional[float]
    yes_ask: Optional[float]
    yes_mid: Optional[float]
    strike_type: str
    floor_strike: Optional[float]
    cap_strike: Optional[float]


@dataclass
class EventScan:
    event: str
    series: str
    close_time: str
    hours_to_close: float
    selected: bool
    overround_mid: Optional[float] = None
    candidates: list = field(default_factory=list)
    brackets: list = field(default_factory=list)       # all brackets (for worst case)
    skips: list = field(default_factory=list)          # (ticker or event, reason)


def _quote(m: dict) -> tuple[Optional[float], Optional[float]]:
    """(yes_bid, yes_ask) from a market listing; 0 bid / 1 ask mean 'none'."""
    b, a = fp(m.get("yes_bid_dollars")), fp(m.get("yes_ask_dollars"))
    return (b if b and b > 0 else None), (a if a and a < 1 else None)


def scan_event(event: str, markets: list[dict], now: datetime, cfg: ScanConfig) -> EventScan:
    series = event.split("-")[0]
    close = max(parse_time(m["close_time"]) for m in markets)
    hours = (close - now).total_seconds() / 3600
    out = EventScan(event, series, close.isoformat(), round(hours, 2), False)
    brackets = []
    mids = []
    for m in markets:
        b, a = _quote(m)
        mid = (b + a) / 2 if b is not None and a is not None else None
        if mid is not None:
            mids.append(mid)
        brackets.append(Bracket(m["ticker"], b, a, mid, m.get("strike_type", ""),
                                m.get("floor_strike"), m.get("cap_strike")))
    out.brackets = [asdict(x) for x in brackets]
    out.overround_mid = round(sum(mids), 4) if len(mids) == len(markets) else None

    part = event_partition(markets)
    if not part["is_partition"]:
        out.skips.append((event, "not a partition (nested thresholds or gaps)"))
        return out
    if hours < cfg.min_hours:
        out.skips.append((event, f"closes in {hours:.2f}h < min {cfg.min_hours}h"))
        return out
    if hours > cfg.max_hours:
        out.skips.append((event, f"closes in {hours:.1f}h > max {cfg.max_hours}h"))
        return out
    if cfg.min_overround is not None:
        if out.overround_mid is None:
            out.skips.append((event, "overround unknown (a bracket is unquoted)"))
            return out
        if out.overround_mid < cfg.min_overround:
            out.skips.append((event, f"overround {out.overround_mid:.3f} < {cfg.min_overround}"))
            return out
    for br in brackets:
        if br.yes_bid is None:
            out.skips.append((br.ticker, "no YES bid (nobody is buying this longshot)"))
        elif br.yes_ask is None:
            out.skips.append((br.ticker, "no YES ask (no NO bids to price against)"))
        elif not cfg.band_lo <= br.yes_mid <= cfg.band_hi:
            out.skips.append((br.ticker, f"YES mid {br.yes_mid:.3f} outside band "
                                         f"[{cfg.band_lo}, {cfg.band_hi}]"))
        else:
            out.candidates.append(asdict(br))
    out.selected = bool(out.candidates)
    if not out.selected:
        out.skips.append((event, "no bracket in band"))
    return out


def scan_series(client: PublicClient, series_list: list[str], cfg: ScanConfig,
                now: Optional[datetime] = None) -> list[EventScan]:
    now = now or datetime.now(timezone.utc)
    out = []
    for s in series_list:
        by_event = defaultdict(list)
        for m in client.paginate("/markets", "markets",
                                 {"series_ticker": s, "status": "open", "limit": 1000}):
            by_event[m["event_ticker"]].append(m)
        for ev in sorted(by_event):
            out.append(scan_event(ev, by_event[ev], now, cfg))
    return out


def demo_event() -> tuple[str, list[dict]]:
    ev = "KXHIGHNY-26DEC22"
    rows = [("T40", "less", None, 40, "0.03", "0.05"), ("B40.5", "between", 40, 41, "0.10", "0.13"),
            ("B42.5", "between", 42, 43, "0.30", "0.33"), ("B44.5", "between", 44, 45, "0.36", "0.40"),
            ("B46.5", "between", 46, 47, "0.12", "0.15"), ("T47", "greater", 47, None, "0.00", "0.04")]
    return ev, [{"ticker": f"{ev}-{s}", "event_ticker": ev, "strike_type": st, "floor_strike": f,
                 "cap_strike": c, "yes_bid_dollars": b, "yes_ask_dollars": a,
                 "close_time": "2026-12-23T04:59:00Z"} for s, st, f, c, b, a in rows]


def print_scan(scans: list[EventScan]) -> None:
    for s in scans:
        flag = "SELECT" if s.selected else "skip  "
        ov = f"{s.overround_mid:.3f}" if s.overround_mid is not None else "  n/a"
        print(f"{flag} {s.event:24} closes in {s.hours_to_close:6.1f}h  overround {ov}  "
              f"candidates {len(s.candidates)}")
        for c in s.candidates:
            print(f"         + {c['ticker']:30} YES {c['yes_bid']:.2f}/{c['yes_ask']:.2f}")
        for who, why in s.skips:
            print(f"         - {who}: {why}")


def main() -> None:
    p = argparse.ArgumentParser(description="Scan Kalshi events for longshot brackets")
    p.add_argument("--series", nargs="+")
    p.add_argument("--band", nargs=2, type=float, default=[0.05, 0.20])
    p.add_argument("--min-hours", type=float, default=1.0)
    p.add_argument("--max-hours", type=float, default=48.0)
    p.add_argument("--min-overround", type=float, default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    cfg = ScanConfig(args.band[0], args.band[1], args.min_hours, args.max_hours, args.min_overround)
    if args.demo or not args.series:
        ev, ms = demo_event()
        scans = [scan_event(ev, ms, datetime(2026, 12, 22, 12, tzinfo=timezone.utc), cfg)]
    else:
        scans = scan_series(PublicClient(), args.series, cfg)
    if args.json:
        print(json.dumps([asdict(s) for s in scans], indent=2))
    else:
        print_scan(scans)


if __name__ == "__main__":
    main()
