#!/usr/bin/env python3
"""Scorecard for a set of fill-conditioned results, from a registry or a file.

Metrics (all from lifecycle.scorecard):
  trades, days, events, total P&L, stake, EV per stake
  wins vs wins expected at the prices paid, and p(no edge) = P(at least this
    many wins if every price was fair)
  with --claimed-edge e: P(at most this many wins if the edge were e), the
    pre-registered falsification test
  top-5 share of profit by event, P&L of the chronological halves, max drawdown

Sources:
  --root DIR NAME            the strategy's current evaluation window
  --results FILE.jsonl       any results file in the lifecycle format
  --from-replay FILE.json    kalshi-longshot-fade replay_fade.py --json output
                             (each filled NO position becomes one result)

Usage:
    python scorecard.py --demo
    python scorecard.py --root lifecycle longshot-fade-wx
    python scorecard.py --from-replay replay.json --claimed-edge 0.03
    python scorecard.py --from-replay replay.json --write results.jsonl

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lifecycle import Registry, scorecard  # noqa: E402


def replay_results(replay: dict, stage: str = "backtest") -> list[dict]:
    """replay_fade.py --json -> results. NO positions: won when the bracket
    resolved NO; p_implied = the NO price paid."""
    out = []
    for e in replay["events"]:
        ts = datetime.strptime(e["day"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        for tk, f in e["fills"].items():
            n, q, fee = f["contracts"], f["price"], f.get("fees", 0.0)
            won = f["result"] == "no"
            pnl = n * (1 - q) - fee if won else -(n * q + fee)
            out.append({"ts": ts, "stage": stage, "event": e["event"], "ticker": tk,
                        "stake": round(n * q + fee, 6), "pnl": round(pnl, 6), "won": won,
                        "p_implied": q, "cohort": "maker", "source": "replay (upper bound)"})
    return out


def print_score(s: dict) -> None:
    for k, v in s.items():
        print(f"  {k:26} {v}")


def main() -> None:
    p = argparse.ArgumentParser(description="Scorecard for fill-conditioned results")
    p.add_argument("name", nargs="?")
    p.add_argument("--root")
    p.add_argument("--results")
    p.add_argument("--from-replay")
    p.add_argument("--claimed-edge", type=float)
    p.add_argument("--reference-ev", type=float)
    p.add_argument("--write", help="also write the converted results as JSONL")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo:
        demo = {"events": [
            {"event": "KXHIGHNY-26DEC01", "day": "2026-12-01",
             "fills": {"KXHIGHNY-26DEC01-B40.5": {"contracts": 22, "price": 0.88, "fees": 0, "result": "no"},
                       "KXHIGHNY-26DEC01-B46.5": {"contracts": 23, "price": 0.86, "fees": 0, "result": "no"}}},
            {"event": "KXHIGHNY-26DEC02", "day": "2026-12-02",
             "fills": {"KXHIGHNY-26DEC02-B44.5": {"contracts": 22, "price": 0.88, "fees": 0, "result": "yes"}}}]}
        rows = replay_results(demo)
        print(f"{len(rows)} results from a 2-event replay")
        print_score(scorecard(rows, claimed_edge=0.03))
        return
    if args.from_replay:
        rows = replay_results(json.loads(Path(args.from_replay).read_text()))
    elif args.results:
        with open(args.results) as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    elif args.root and args.name:
        reg = Registry(args.root)
        rows = reg.window(args.name)
        if args.claimed_edge is None:
            args.claimed_edge = reg.get(args.name)["kill"].get("claimed_edge")
    else:
        p.error("give --root and a name, --results, --from-replay, or --demo")
    if not rows:
        sys.exit("no results")
    if args.write:
        with open(args.write, "w") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
    print_score(scorecard(rows, args.claimed_edge, args.reference_ev))


if __name__ == "__main__":
    main()
