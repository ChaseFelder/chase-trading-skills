#!/usr/bin/env python3
"""Declare strategies, record their results, and keep the decision log honest.

Commands:
  declare      register a strategy (or change it) from a JSON declaration;
               refused once results exist under the current version unless
               --redeclare "<reason>" is given (the evaluation window restarts)
  add-results  append fill-conditioned results from a JSONL file
  import-paper convert a kalshi-execution-stack paper ledger's settlements
               into results (one per settled position)
  show / list  current declaration(s) and stage
  end          kill or retire a strategy with a reason
  log          print the decision log; `verify` checks its hash chain

Declaration file (JSON):
  {"name": "longshot-fade-wx", "stage": "paper",
   "hypothesis": "Maker NO bids on $0.05-0.20 weather brackets win more often than price implies",
   "rules": {"band": [0.05, 0.20], "event_loss_cap_pct": 0.02, "pull_minutes": 30},
   "gates": {"min_trades": 150, "min_days": 14, "min_ev_per_stake": 0.0,
             "max_p_value": 0.10, "max_top5_share": 0.5, "both_halves_positive": true},
   "kill": {"claimed_edge": 0.03, "claimed_edge_p_below": 0.02, "max_loss": 50}}

Usage:
    python registry.py --demo
    python registry.py --root lifecycle declare decl.json
    python registry.py --root lifecycle add-results longshot-fade-wx results.jsonl
    python registry.py --root lifecycle import-paper longshot-fade-wx paper/fade/ledger.jsonl --strategy-tag longshot-fade
    python registry.py --root lifecycle declare decl_v2.json --redeclare "band was 5-20c; widening to 3-20c"
    python registry.py --root lifecycle verify

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lifecycle import LifecycleError, Registry  # noqa: E402

DEFAULT_ROOT = "lifecycle"


def paper_ledger_results(path: str, strategy_tag: str | None = None, stage: str = "paper") -> list[dict]:
    """Settlements in a PaperExchange ledger -> results. p_implied = average
    entry price (cost / contracts); stake = cost + fees; won = side == result."""
    out = []
    with open(path) as fh:
        for line in fh:
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("event") != "settle" or (strategy_tag and e.get("strategy") != strategy_tag):
                continue
            if not e.get("count"):
                continue
            out.append({"ts": e["ts"], "stage": stage, "event": e["ticker"].rsplit("-", 1)[0],
                        "ticker": e["ticker"], "stake": round(e["cost"] + e["fees"], 6),
                        "pnl": e["pnl"], "won": e["side"] == e["result"],
                        "p_implied": round(e["cost"] / e["count"], 6), "cohort": "maker",
                        "source": "paper_ledger"})
    return out


def demo() -> None:
    root = Path(tempfile.mkdtemp()) / "lifecycle"
    reg = Registry(root)
    decl = {"name": "demo-fade", "stage": "paper", "hypothesis": "tail fade beats price",
            "rules": {"band": [0.05, 0.20]},
            "gates": {"min_trades": 3, "min_ev_per_stake": 0.0},
            "kill": {"max_loss": 50}}
    reg.declare(decl)
    print("declared v1")
    reg.add_results("demo-fade", [{"ts": "2026-12-01T20:00:00Z", "stake": 8.8, "pnl": 1.2,
                                   "won": True, "p_implied": 0.88, "event": "E1"}])
    try:
        reg.declare(dict(decl, gates={"min_trades": 2, "min_ev_per_stake": 0.0}))
    except LifecycleError as e:
        print("refused:", e)
    d = reg.declare(dict(decl, gates={"min_trades": 2, "min_ev_per_stake": 0.0}),
                    redeclare_reason="min_trades 3 was a typo for the demo")
    print(f"re-declared v{d['version']}; window now has {len(reg.window('demo-fade'))} results")
    print("log verify:", reg.log.verify())
    for r in reg.log.records():
        print(f"  {r['kind']:9} v{r.get('version')}  reason={r.get('reason')}")


def main() -> None:
    p = argparse.ArgumentParser(description="Strategy registry and decision log")
    p.add_argument("--root", default=DEFAULT_ROOT)
    p.add_argument("--demo", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("declare")
    s.add_argument("file")
    s.add_argument("--redeclare", metavar="REASON")
    s = sub.add_parser("add-results")
    s.add_argument("name")
    s.add_argument("file")
    s = sub.add_parser("import-paper")
    s.add_argument("name")
    s.add_argument("ledger")
    s.add_argument("--strategy-tag", help="only settlements of this paper strategy")
    s = sub.add_parser("show")
    s.add_argument("name")
    sub.add_parser("list")
    s = sub.add_parser("end")
    s.add_argument("name")
    s.add_argument("how", choices=["killed", "retired"])
    s.add_argument("--reason", required=True)
    sub.add_parser("log")
    sub.add_parser("verify")
    args = p.parse_args()
    if args.demo or not args.cmd:
        demo()
        return
    reg = Registry(args.root)
    try:
        if args.cmd == "declare":
            d = reg.declare(json.loads(Path(args.file).read_text()), args.redeclare)
            print(f"{d['name']}: v{d['version']} stage {d['stage']} hash {d['hash']}")
        elif args.cmd == "add-results":
            with open(args.file) as fh:
                rows = [json.loads(line) for line in fh if line.strip()]
            print(f"added {reg.add_results(args.name, rows)} results")
        elif args.cmd == "import-paper":
            stage = reg.get(args.name)["stage"]
            rows = paper_ledger_results(args.ledger, args.strategy_tag, stage)
            print(f"added {reg.add_results(args.name, rows)} results from settlements")
        elif args.cmd == "show":
            print(json.dumps(reg.get(args.name), indent=2))
        elif args.cmd == "list":
            for n in reg.names():
                d = reg.get(n)
                print(f"{n:30} {d['stage']:12} v{d['version']}  window {len(reg.window(n))} results")
        elif args.cmd == "end":
            d = reg.end(args.name, args.how, args.reason)
            print(f"{args.name}: {d['stage']}")
        elif args.cmd == "log":
            for r in reg.log.records():
                print(json.dumps(r))
        elif args.cmd == "verify":
            ok, why = reg.log.verify()
            print("decision log:", why)
            sys.exit(0 if ok else 1)
    except LifecycleError as e:
        sys.exit(f"refused: {e}")


if __name__ == "__main__":
    main()
