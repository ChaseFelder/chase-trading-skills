#!/usr/bin/env python3
"""Judge a strategy against the gates and kill conditions declared for its stage.

Prints the scorecard and a verdict:
  KILL      a pre-declared kill condition fired (checked first)
  PROMOTE   every declared gate passed
  CONTINUE  neither: keep collecting evidence under the same rules

--record writes the verdict to the decision log. Acting on it is explicit:
  --apply-kill                 end the strategy as killed when the verdict is KILL
  --promote-to STAGE --next decl.json [--approved-by NAME]
                               move to the next stage with the gates and kill
                               conditions declared in decl.json, only when the
                               verdict is PROMOTE. micro_probe and live need
                               --approved-by: those stages risk real money.

Usage:
    python gate_check.py --demo
    python gate_check.py --root lifecycle longshot-fade-wx
    python gate_check.py --root lifecycle longshot-fade-wx --record --apply-kill
    python gate_check.py --root lifecycle longshot-fade-wx --record \
        --promote-to micro_probe --next probe_decl.json --approved-by Chase
    python gate_check.py --root lifecycle longshot-fade-wx --reference-ev 0.031  # live/paper ratio gate

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lifecycle import LifecycleError, Registry, evaluate  # noqa: E402


def print_verdict(name: str, v) -> None:
    s = v.score
    print(f"{name}: {v.decision}")
    print(f"  trades {s['trades']}  days {s['days']}  pnl {s['total_pnl']:+.2f}  "
          f"EV/stake {s['ev_per_stake']}  wins {s['wins']} vs {s['expected_wins_at_price']} at price"
          f"  p(no edge) {s['p_value_no_edge']}")
    if "p_value_claimed" in s:
        print(f"  claimed edge {s['claimed_edge']:+.3f}: expected {s['expected_wins_if_claimed']} wins, "
              f"P(<= observed | claimed) {s['p_value_claimed']}")
    print(f"  top-5 share {s['top5_share']}  halves {s['first_half_pnl']:+.2f} / {s['second_half_pnl']:+.2f}"
          f"  max drawdown {s['max_drawdown']:.2f}")
    for x in v.kills:
        print("  KILL  ", x)
    for x in v.failed:
        print("  fail  ", x)
    for x in v.passed:
        print("  pass  ", x)


def synthetic(n: int, p_implied: float, p_true: float, seed: int, t0: float = 1_796_000_000):
    rng = random.Random(seed)
    rows = []
    for i in range(n):
        won = rng.random() < p_true
        stake = 10 * p_implied
        rows.append({"ts": t0 + i * 3 * 3600, "event": f"E{i}", "stake": stake,
                     "pnl": (10 - stake) if won else -stake, "won": won, "p_implied": p_implied,
                     "cohort": "maker"})
    return rows


def demo() -> None:
    root = Path(tempfile.mkdtemp()) / "lifecycle"
    reg = Registry(root)
    base = {"stage": "paper", "rules": {"band": [0.05, 0.20]},
            "gates": {"min_trades": 300, "min_days": 14, "max_p_value": 0.05,
                      "min_ev_per_stake": 0.0, "max_top5_share": 0.5, "both_halves_positive": True},
            "kill": {"claimed_edge": 0.03, "claimed_edge_p_below": 0.02}}
    for name, p_true in (("zero-edge", 0.88), ("real-edge", 0.93)):
        reg.declare(dict(base, name=name, hypothesis=f"NO at 0.88 wins {p_true:.2f}"))
        reg.add_results(name, synthetic(400, 0.88, p_true, seed=11))
        print_verdict(name, evaluate(reg.get(name), reg.window(name)))
        print()


def main() -> None:
    p = argparse.ArgumentParser(description="Gate check for one strategy")
    p.add_argument("name", nargs="?")
    p.add_argument("--root", default="lifecycle")
    p.add_argument("--reference-ev", type=float, help="paper EV/stake, for the fill_ratio gate")
    p.add_argument("--record", action="store_true")
    p.add_argument("--apply-kill", action="store_true")
    p.add_argument("--promote-to")
    p.add_argument("--next", help="JSON with the next stage's gates, kill (and optional rules)")
    p.add_argument("--approved-by")
    p.add_argument("--json", action="store_true")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo or not args.name:
        demo()
        return
    reg = Registry(args.root)
    try:
        decl = reg.get(args.name)
        v = evaluate(decl, reg.window(args.name), args.reference_ev)
        if args.json:
            print(json.dumps(asdict(v), indent=2))
        else:
            print_verdict(args.name, v)
        if args.record:
            reg.log.append("verdict", args.name, version=decl["version"], stage=decl["stage"],
                           decision=v.decision, kills=v.kills, failed=v.failed, score=v.score)
        if args.apply_kill and v.decision == "KILL":
            reg.end(args.name, "killed", "; ".join(v.kills), evidence=v.score)
            print(f"{args.name}: killed")
        if args.promote_to:
            if v.decision != "PROMOTE":
                sys.exit(f"refused: verdict is {v.decision}, not PROMOTE")
            if not args.next:
                sys.exit("refused: --next <decl.json> must declare the next stage's gates and kill "
                         "conditions before it starts")
            nxt = json.loads(Path(args.next).read_text())
            d = reg.promote(args.name, args.promote_to, v.score, nxt["gates"], nxt["kill"],
                            args.approved_by, nxt.get("rules"))
            print(f"{args.name}: promoted to {d['stage']} (v{d['version']})")
    except LifecycleError as e:
        sys.exit(f"refused: {e}")


if __name__ == "__main__":
    main()
