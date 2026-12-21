#!/usr/bin/env python3
"""House-money size ratchet (prediction-market-live-ops scaling doctrine).

Size moves through declared steps (multiples of a base risk unit). From step
i to i+1 only when ALL of these hold for the results at step i:

  1. realized profit at this step covers the next step's incremental risk:
        pnl_at_step >= (steps[i+1] - steps[i]) x unit_risk
  2. at least min_trades fill-conditioned results at this step
  3. EV continuity: EV per stake at this step >= continuity x the reference
     EV per stake (the paper result, or the previous step's)

Drop back one step when the trailing `trail_n` results have EV per stake below
`drop_below` (trailing degradation). Otherwise hold. Every move is written to
the decision log; the ratchet never skips steps and never moves on unrecorded
results.

The ratchet's settings live in the strategy's declared rules under "ratchet",
so they are frozen like every other rule:
  "ratchet": {"steps": [1, 2, 4, 8], "unit_risk": 5.0, "min_trades": 30,
              "continuity": 0.5, "trail_n": 20, "drop_below": 0.0}

Usage:
    python ratchet.py --demo
    python ratchet.py --root lifecycle longshot-fade-wx --reference-ev 0.031
    python ratchet.py --root lifecycle longshot-fade-wx --reference-ev 0.031 --apply

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lifecycle import LifecycleError, Registry  # noqa: E402


@dataclass
class RatchetConfig:
    steps: tuple = (1, 2, 4, 8)
    unit_risk: float = 5.0
    min_trades: int = 30
    continuity: float = 0.5
    trail_n: int = 20
    drop_below: float = 0.0

    @classmethod
    def from_rules(cls, rules: dict) -> "RatchetConfig":
        r = rules.get("ratchet")
        if not r:
            raise LifecycleError("no 'ratchet' in the declared rules")
        c = cls(**{k: v for k, v in r.items() if k in cls.__dataclass_fields__})
        c.steps = tuple(c.steps)
        if list(c.steps) != sorted(c.steps) or len(set(c.steps)) != len(c.steps):
            raise LifecycleError("ratchet steps must be strictly increasing")
        return c


def _ev(rows: list[dict]) -> Optional[float]:
    stake = sum(r["stake"] for r in rows)
    return sum(r["pnl"] for r in rows) / stake if stake else None


def decide(cfg: RatchetConfig, step: int, rows_at_step: list[dict],
           reference_ev: Optional[float]) -> tuple[str, list[str]]:
    """-> ("UP" | "DOWN" | "HOLD", reasons). rows_at_step: results since this step began."""
    why = []
    trail = rows_at_step[-cfg.trail_n:]
    if step > 0 and len(trail) >= cfg.trail_n:
        ev = _ev(trail)
        if ev is not None and ev < cfg.drop_below:
            return "DOWN", [f"trailing {cfg.trail_n} EV/stake {ev:.4f} < {cfg.drop_below}"]
    if step + 1 >= len(cfg.steps):
        return "HOLD", ["at the top step"]
    pnl = sum(r["pnl"] for r in rows_at_step)
    need = (cfg.steps[step + 1] - cfg.steps[step]) * cfg.unit_risk
    ok = True
    if pnl < need:
        ok = False
        why.append(f"profit at step {pnl:.2f} < incremental risk {need:.2f}")
    if len(rows_at_step) < cfg.min_trades:
        ok = False
        why.append(f"{len(rows_at_step)} results at step < {cfg.min_trades}")
    ev = _ev(rows_at_step)
    if reference_ev is not None and reference_ev > 0:
        if ev is None or ev < cfg.continuity * reference_ev:
            ok = False
            why.append(f"EV/stake {ev} < {cfg.continuity} x reference {reference_ev}")
    elif reference_ev is None:
        ok = False
        why.append("no reference EV/stake supplied (paper or previous step)")
    if ok:
        return "UP", [f"profit {pnl:.2f} >= {need:.2f}, {len(rows_at_step)} results, EV/stake {ev:.4f}"]
    return "HOLD", why


class Ratchet:
    """Ratchet state per strategy at <root>/ratchet/<name>.json."""

    def __init__(self, reg: Registry, name: str):
        self.reg, self.name = reg, name
        self.path = reg.root / "ratchet" / f"{name}.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def state(self) -> dict:
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {"step": 0, "since": self.reg.get(self.name)["effective_from"]}

    def size_multiplier(self) -> float:
        cfg = RatchetConfig.from_rules(self.reg.get(self.name)["rules"])
        return cfg.steps[self.state()["step"]]

    def check(self, reference_ev: Optional[float], apply: bool = False) -> dict:
        decl = self.reg.get(self.name)
        cfg = RatchetConfig.from_rules(decl["rules"])
        st = self.state()
        since = max(st["since"], decl["effective_from"])
        rows = self.reg.results(self.name, since=since, stage=decl["stage"])
        move, why = decide(cfg, st["step"], rows, reference_ev)
        out = {"step": st["step"], "multiplier": cfg.steps[st["step"]], "decision": move,
               "reasons": why, "results_at_step": len(rows)}
        if apply and move in ("UP", "DOWN"):
            new = st["step"] + (1 if move == "UP" else -1)
            self.path.write_text(json.dumps({"step": new, "since": time.time()}))
            self.reg.log.append("ratchet", self.name, frm=cfg.steps[st["step"]], to=cfg.steps[new],
                                decision=move, reasons=why, results=len(rows),
                                pnl=round(sum(r["pnl"] for r in rows), 4))
            out.update(new_step=new, new_multiplier=cfg.steps[new])
        return out


def demo() -> None:
    reg = Registry(Path(tempfile.mkdtemp()) / "lifecycle")
    reg.declare({"name": "demo", "stage": "paper", "hypothesis": "demo",
                 "rules": {"ratchet": {"steps": [1, 2, 4], "unit_risk": 5, "min_trades": 10,
                                       "continuity": 0.5, "trail_n": 10, "drop_below": 0.0}},
                 "gates": {"min_trades": 10}, "kill": {}})
    rt = Ratchet(reg, "demo")
    t = 1_796_000_000
    win = lambda i: {"ts": t + i, "stake": 8.8, "pnl": 1.2, "won": True, "p_implied": 0.88}
    loss = lambda i: {"ts": t + i, "stake": 8.8, "pnl": -8.8, "won": False, "p_implied": 0.88}
    reg.add_results("demo", [win(i) for i in range(5)])
    print("after 5 wins:", rt.check(0.03, apply=True))
    reg.add_results("demo", [win(i) for i in range(5, 12)])
    print("after 12 wins:", rt.check(0.03, apply=True))
    reg.add_results("demo", [loss(i) for i in range(12, 14)] + [win(i) for i in range(14, 22)])
    print("2 losses in the trailing 10:", rt.check(0.03, apply=True))
    print("log ok:", reg.log.verify())


def main() -> None:
    p = argparse.ArgumentParser(description="House-money size ratchet")
    p.add_argument("name", nargs="?")
    p.add_argument("--root", default="lifecycle")
    p.add_argument("--reference-ev", type=float, help="paper (or previous step) EV per stake")
    p.add_argument("--apply", action="store_true", help="move the step and log it")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo or not args.name:
        demo()
        return
    try:
        print(json.dumps(Ratchet(Registry(args.root), args.name).check(args.reference_ev, args.apply),
                         indent=2))
    except LifecycleError as e:
        sys.exit(f"refused: {e}")


if __name__ == "__main__":
    main()
