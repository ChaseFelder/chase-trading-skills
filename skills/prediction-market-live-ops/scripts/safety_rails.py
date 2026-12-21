#!/usr/bin/env python3
"""Live-trading safety rails: halt file, loss breakers, equity floor, size caps.

Implements the "Rails, always" rules from this skill:
  - halt file checked before every order batch (cancel-all on appearance)
  - drawdown breaker with deposit-jump detection, runnable on its own schedule
  - per-order and per-market size caps that log anomaly events
  - equity-floor stand-down
plus daily-loss, weekly-loss and losing-streak breakers.

Venue-agnostic: the rails decide, your code acts. Call ``pre_batch(equity)``
before every order batch; if the decision says ``cancel_all``, cancel every
resting order (and verify the cancels truthfully); if ``allow_new`` is False,
place nothing new. State persists to JSON so trips survive restarts, and
every trip, anomaly and reset is appended to a JSONL ledger.

Severity (highest wins):
  ALLOW       trade normally
  BLOCK_NEW   no new orders; manage existing positions and orders
  HALT        cancel resting orders; no new orders until the halt expires
  STAND_DOWN  cancel everything and stop; needs a manual reset

Defaults follow the multi-market bot design: daily loss 5% of budget (until
next UTC day), weekly loss 10% (48h halt), drawdown from peak 15% (manual
reset), 7 losses in a row (24h halt), equity floor = start equity - max_loss.

Usage:
    python scripts/safety_rails.py --demo
    python scripts/safety_rails.py check  --config rails.json --equity 9420
    python scripts/safety_rails.py status --config rails.json
    python scripts/safety_rails.py reset  --config rails.json --rail drawdown

``check`` is the independent breaker: run it from cron or a scheduler. When
it trips HALT or STAND_DOWN it writes the halt file, so the trading loop
stops at its next batch even if its own checks are broken.

Config JSON keys: see RailConfig. ``budget`` and ``max_loss`` are required.

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

ALLOW = "ALLOW"
BLOCK_NEW = "BLOCK_NEW"
HALT = "HALT"
STAND_DOWN = "STAND_DOWN"
_SEVERITY = {ALLOW: 0, BLOCK_NEW: 1, HALT: 2, STAND_DOWN: 3}


# ── Configuration ───────────────────────────────────────────────────
@dataclass
class RailConfig:
    """Rail limits. Loss limits are fractions of ``budget``."""

    budget: float                       # total budget the rails protect (USD)
    max_loss: float                     # most you accept losing (USD); sets the floor
    daily_loss_pct: float = 0.05        # BLOCK_NEW until next UTC midnight
    weekly_loss_pct: float = 0.10       # HALT for weekly_halt_hours
    weekly_halt_hours: float = 48.0
    max_drawdown_pct: float = 0.15      # from peak equity; BLOCK_NEW until reset
    max_losing_streak: int = 7          # consecutive losing trades
    streak_halt_hours: float = 24.0     # HALT duration after a streak trip
    max_order_contracts: Optional[float] = None   # per-order quantity cap
    max_order_notional: Optional[float] = None    # per-order cost cap (USD)
    max_market_notional: Optional[float] = None   # per-market exposure cap (USD)
    deposit_jump_pct: float = 0.20      # unexplained rise > this x budget = deposit
    halt_file: str = "HALT"
    state_file: str = "rails_state.json"
    ledger_file: str = "rails_ledger.jsonl"

    def __post_init__(self) -> None:
        if self.budget <= 0:
            raise ValueError("budget must be positive")
        if not 0 < self.max_loss <= self.budget:
            raise ValueError("max_loss must be > 0 and <= budget")
        for name in ("daily_loss_pct", "weekly_loss_pct", "max_drawdown_pct", "deposit_jump_pct"):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
        if self.max_losing_streak < 1:
            raise ValueError("max_losing_streak must be >= 1")


@dataclass
class Decision:
    """What the trading loop must do before this batch."""

    action: str
    reasons: list[str] = field(default_factory=list)

    @property
    def allow_new(self) -> bool:
        return self.action == ALLOW

    @property
    def cancel_all(self) -> bool:
        return _SEVERITY[self.action] >= _SEVERITY[HALT]


# ── Rails ───────────────────────────────────────────────────────────
def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SafetyRails:
    """Stateful rail checker. One instance per bot process (or per check run)."""

    def __init__(self, config: RailConfig, clock: Callable[[], datetime] = _utcnow) -> None:
        self.cfg = config
        self.clock = clock
        self.state = self._load_state()

    # ── persistence ──
    def _load_state(self) -> dict:
        path = Path(self.cfg.state_file)
        if path.exists():
            with open(path) as f:
                return json.load(f)
        return {
            "day_key": None, "day_baseline": None,
            "week_key": None, "week_baseline": None,
            "peak": None, "floor": None, "last_equity": None,
            "losing_streak": 0,
            "weekly_tripped_week": None,  # weekly rail trips at most once per week
            "trips": {},  # rail -> {"action", "until" (iso or None), "reason"}
        }

    def _save_state(self) -> None:
        path = Path(self.cfg.state_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".rails_state.")
        with os.fdopen(fd, "w") as f:
            json.dump(self.state, f, indent=2)
        os.replace(tmp, path)  # atomic: a crash never leaves half-written state

    def _ledger(self, event: str, **data) -> None:
        rec = {"ts": self.clock().isoformat(), "event": event, **data}
        with open(self.cfg.ledger_file, "a") as f:
            f.write(json.dumps(rec) + "\n")

    # ── cash flows ──
    def record_cash_flow(self, amount: float, note: str = "") -> None:
        """Record a deposit (+) or withdrawal (-) so it is not read as P&L.

        Shifts every baseline, the peak and the floor by the same amount, so
        the room left before any rail trips is unchanged by cash flows.
        """
        s = self.state
        for key in ("day_baseline", "week_baseline", "peak", "floor", "last_equity"):
            if s[key] is not None:
                s[key] += amount
        self._ledger("cash_flow", amount=amount, note=note)
        self._save_state()

    # ── equity-driven breakers ──
    def _roll_periods(self, now: datetime, equity: float) -> None:
        s = self.state
        day_key = now.strftime("%Y-%m-%d")
        iso = now.isocalendar()
        week_key = f"{iso[0]}-W{iso[1]:02d}"
        if s["day_key"] != day_key:
            s["day_key"], s["day_baseline"] = day_key, equity
        if s["week_key"] != week_key:
            s["week_key"], s["week_baseline"] = week_key, equity

    def _trip(self, rail: str, action: str, reason: str, until: Optional[datetime]) -> None:
        current = self.state["trips"].get(rail)
        if current and current["action"] == action:
            return  # already tripped; keep the original expiry
        self.state["trips"][rail] = {
            "action": action,
            "until": until.isoformat() if until else None,
            "reason": reason,
        }
        self._ledger("trip", rail=rail, action=action, reason=reason,
                     until=until.isoformat() if until else None)

    def update_equity(self, equity: float) -> None:
        """Feed the latest account equity (cash + positions marked to market)."""
        cfg, s, now = self.cfg, self.state, self.clock()

        if s["floor"] is None:
            s["floor"] = equity - cfg.max_loss
            self._ledger("session_start", equity=equity, floor=s["floor"])

        # Deposit-jump detection: an unexplained jump up is treated as a deposit,
        # so it cannot create loss room. Drops are never explained away.
        if s["last_equity"] is not None:
            jump = equity - s["last_equity"]
            if jump > cfg.deposit_jump_pct * cfg.budget:
                self._ledger("anomaly", kind="deposit_jump", jump=jump,
                             note="treated as deposit; record cash flows explicitly")
                self.record_cash_flow(jump, note="auto: unexplained equity jump")

        self._roll_periods(now, equity)
        s["peak"] = equity if s["peak"] is None else max(s["peak"], equity)
        s["last_equity"] = equity

        day_loss = (s["day_baseline"] - equity) / cfg.budget
        week_loss = (s["week_baseline"] - equity) / cfg.budget
        drawdown = (s["peak"] - equity) / s["peak"] if s["peak"] > 0 else 0.0

        if equity <= s["floor"]:
            self._trip("equity_floor", STAND_DOWN,
                       f"equity {equity:,.2f} <= floor {s['floor']:,.2f}", None)
        if week_loss >= cfg.weekly_loss_pct and s.get("weekly_tripped_week") != s["week_key"]:
            s["weekly_tripped_week"] = s["week_key"]
            self._trip("weekly_loss", HALT,
                       f"weekly loss {week_loss:.1%} of budget >= {cfg.weekly_loss_pct:.0%}",
                       now + timedelta(hours=cfg.weekly_halt_hours))
        if day_loss >= cfg.daily_loss_pct:
            next_midnight = datetime(now.year, now.month, now.day, tzinfo=timezone.utc) + timedelta(days=1)
            self._trip("daily_loss", BLOCK_NEW,
                       f"daily loss {day_loss:.1%} of budget >= {cfg.daily_loss_pct:.0%}",
                       next_midnight)
        if drawdown >= cfg.max_drawdown_pct:
            self._trip("drawdown", BLOCK_NEW,
                       f"drawdown {drawdown:.1%} from peak >= {cfg.max_drawdown_pct:.0%}", None)
        self._save_state()

    def record_trade_result(self, pnl: float) -> None:
        """Feed each closed/settled trade's net P&L for the losing-streak rail."""
        s = self.state
        if pnl < 0:
            s["losing_streak"] += 1
        elif pnl > 0:
            s["losing_streak"] = 0
        if s["losing_streak"] >= self.cfg.max_losing_streak:
            self._trip("losing_streak", HALT,
                       f"{s['losing_streak']} losing trades in a row",
                       self.clock() + timedelta(hours=self.cfg.streak_halt_hours))
            s["losing_streak"] = 0  # the halt is the response; count afresh after it
        self._save_state()

    # ── decisions ──
    def _expire_trips(self) -> None:
        now = self.clock()
        for rail, trip in list(self.state["trips"].items()):
            if trip["until"] and datetime.fromisoformat(trip["until"]) <= now:
                del self.state["trips"][rail]
                self._ledger("trip_expired", rail=rail)

    def halt_file_present(self) -> bool:
        return Path(self.cfg.halt_file).exists()

    def decision(self) -> Decision:
        """Current decision from the halt file and active trips (no equity update)."""
        self._expire_trips()
        action, reasons = ALLOW, []
        if self.halt_file_present():
            action, reasons = STAND_DOWN, [f"halt file {self.cfg.halt_file} present"]
        for rail, trip in self.state["trips"].items():
            until = f" until {trip['until']}" if trip["until"] else " until manual reset"
            reasons.append(f"{rail}: {trip['reason']}{until}")
            if _SEVERITY[trip["action"]] > _SEVERITY[action]:
                action = trip["action"]
        self._save_state()
        return Decision(action, reasons)

    def pre_batch(self, equity: Optional[float] = None) -> Decision:
        """Call before every order batch. Pass equity when you have a fresh mark."""
        if equity is not None:
            self.update_equity(equity)
        d = self.decision()
        if d.action != ALLOW:
            self._ledger("batch_blocked", action=d.action, reasons=d.reasons)
        return d

    def check_order(self, market: str, contracts: float, notional: float,
                    market_notional_after: float) -> tuple[bool, list[str]]:
        """Per-order and per-market caps. Violations are rejected and logged."""
        cfg, problems = self.cfg, []
        if cfg.max_order_contracts is not None and contracts > cfg.max_order_contracts:
            problems.append(f"order {contracts:g} contracts > cap {cfg.max_order_contracts:g}")
        if cfg.max_order_notional is not None and notional > cfg.max_order_notional:
            problems.append(f"order ${notional:,.2f} > cap ${cfg.max_order_notional:,.2f}")
        if cfg.max_market_notional is not None and market_notional_after > cfg.max_market_notional:
            problems.append(f"{market} exposure ${market_notional_after:,.2f} "
                            f"> cap ${cfg.max_market_notional:,.2f}")
        if problems:
            self._ledger("anomaly", kind="order_cap", market=market, contracts=contracts,
                         notional=notional, problems=problems)
        return (not problems), problems

    def reset(self, rail: str, note: str = "") -> bool:
        """Clear a tripped rail after review. Returns False if it was not tripped."""
        if rail not in self.state["trips"]:
            return False
        del self.state["trips"][rail]
        if rail == "drawdown" and self.state["last_equity"] is not None:
            self.state["peak"] = self.state["last_equity"]  # new peak baseline after review
        self._ledger("reset", rail=rail, note=note)
        self._save_state()
        return True


def write_halt_file(path: str, reason: str) -> None:
    with open(path, "w") as f:
        f.write(f"{_utcnow().isoformat()} {reason}\n")


# ── CLI ─────────────────────────────────────────────────────────────
def load_config(path: str) -> RailConfig:
    with open(path) as f:
        return RailConfig(**json.load(f))


def run_demo() -> None:
    """Simulate one bot session against the rails in a temp directory."""
    tmp = Path(tempfile.mkdtemp(prefix="rails_demo_"))
    cfg = RailConfig(budget=1_000.0, max_loss=200.0, max_order_notional=20.0,
                     max_market_notional=100.0, halt_file=str(tmp / "HALT"),
                     state_file=str(tmp / "state.json"), ledger_file=str(tmp / "ledger.jsonl"))
    t = [datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)]
    rails = SafetyRails(cfg, clock=lambda: t[0])

    def step(label: str, equity: Optional[float] = None, hours: float = 0.0) -> None:
        t[0] += timedelta(hours=hours)
        d = rails.pre_batch(equity)
        eq = f"equity ${equity:,.0f}" if equity is not None else "no new mark"
        print(f"  {t[0]:%a %H:%M}  {label:<34} {eq:<16} -> {d.action}"
              + (" (cancel all)" if d.cancel_all else ""))
        for r in d.reasons:
            print(f"{'':>10}{r}")

    print(f"Budget $1,000, max loss $200 (floor $800). State in {tmp}\n")
    step("session start", 1_000)
    ok, why = rails.check_order("KXHIGHNY-B45", contracts=30, notional=25.5, market_notional_after=25.5)
    print(f"{'':>10}order $25.50 -> {'accepted' if ok else 'rejected: ' + '; '.join(why)}")
    write_halt_file(cfg.halt_file, "operator kill switch")
    step("operator creates the halt file", 998, hours=1)
    os.remove(cfg.halt_file)
    step("operator removes it", 998, hours=1)
    step("deposit of $500 not recorded", 1_498, hours=1)
    step("losses pile up", 1_430, hours=1)
    step("next day, fresh daily baseline", 1_440, hours=12)
    for _ in range(7):
        rails.record_trade_result(-3.0)
    step("after 7 losing trades in a row", 1_440, hours=1)
    step("streak halt expired", 1_440, hours=24)
    step("bad week", 1_395, hours=1)
    step("keeps falling", 1_295, hours=1)
    print(f"\nLedger: {cfg.ledger_file}")


def main() -> None:
    p = argparse.ArgumentParser(description="Live-trading safety rails")
    p.add_argument("--demo", action="store_true", help="simulate a session")
    sub = p.add_subparsers(dest="cmd")
    c = sub.add_parser("check", help="independent breaker: update equity, write halt file on trip")
    c.add_argument("--config", required=True)
    c.add_argument("--equity", type=float, required=True)
    s = sub.add_parser("status", help="print the current decision")
    s.add_argument("--config", required=True)
    r = sub.add_parser("reset", help="clear a tripped rail after review")
    r.add_argument("--config", required=True)
    r.add_argument("--rail", required=True,
                   choices=["daily_loss", "weekly_loss", "drawdown", "losing_streak", "equity_floor"])
    r.add_argument("--note", default="")
    args = p.parse_args()

    if args.demo or args.cmd is None:
        run_demo()
        return
    cfg = load_config(args.config)
    rails = SafetyRails(cfg)
    if args.cmd == "check":
        rails.update_equity(args.equity)
        d = rails.decision()
        if d.cancel_all and not rails.halt_file_present():
            write_halt_file(cfg.halt_file, "; ".join(d.reasons))
        print(json.dumps({"action": d.action, "reasons": d.reasons}))
        sys.exit(0 if d.action == ALLOW else 2)
    if args.cmd == "status":
        d = rails.decision()
        print(json.dumps({"action": d.action, "reasons": d.reasons, "state": rails.state}, indent=2))
    if args.cmd == "reset":
        ok = rails.reset(args.rail, args.note)
        print(f"{args.rail}: {'cleared' if ok else 'was not tripped'}")


if __name__ == "__main__":
    main()
