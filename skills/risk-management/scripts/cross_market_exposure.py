#!/usr/bin/env python3
"""One budget across markets: Kalshi binary contracts, stocks and crypto.

Measures every position in USD against a single total budget and per-market
allocations, and reports two numbers per position and in total:

  deployed      capital tied up (Kalshi cost basis; stock/crypto market value)
  worst case    the most the position can lose from here
                  Kalshi: exact, from settlement scenarios (see below)
                  long stock/crypto: down to the stop, or to zero with no stop
                  short stock: up to the stop; unbounded with no stop (BREACH)

Kalshi worst case. A contract pays $1 if its side wins. Buying YES at p risks
p per contract; buying NO at q risks q. Positions in one event are summed
(always a safe upper bound) unless the event is declared mutually exclusive
(range brackets: at most one resolves YES). Then every outcome is priced,
"bracket k resolves YES" for each held bracket, plus "none of the held
brackets" unless the event says the held brackets cover every outcome, and
the worst outcome is the event's worst case. Threshold ladders ("above X")
are nested, not exclusive: leave them undeclared.

Checks (defaults from the multi-market bot design and this skill):
  - total deployed <= 80% of budget
  - each market's deployed <= its allocation of the budget
  - single position <= 10% of budget (Kalshi: per event, by worst case);
    crypto caps by token type: blue-chip 10%, mid-cap 5%, small-cap 2%,
    micro/pumpfun 0.5%
  - total worst case <= max_loss, if you set max_loss (a simultaneous worst
    case would otherwise breach your loss tolerance)
  - new trades (--new): cost <= 2% of that market's allocation, and no check
    that passes now may fail after the trade

Usage:
    python scripts/cross_market_exposure.py --demo
    python scripts/cross_market_exposure.py --input portfolio.json
    python scripts/cross_market_exposure.py --input portfolio.json --new '{"market": "stocks", ...}'

Input JSON (prices in dollars; Kalshi "price" is your average entry, 0.01-0.99,
and "fees" the total fees paid on it, in dollars):
{
  "budget": 10000, "max_loss": 2000,
  "allocations": {"kalshi": 0.5, "stocks": 0.3, "crypto": 0.2},
  "events": {"KXHIGHNY-26DEC21": {"mutually_exclusive": true, "covers_all_outcomes": false}},
  "positions": [
    {"market": "kalshi", "event": "KXHIGHNY-26DEC21", "ticker": "KXHIGHNY-26DEC21-B45",
     "side": "no", "contracts": 100, "price": 0.88, "fees": 0.75},
    {"market": "stocks", "symbol": "SPY", "shares": 10, "mark": 600, "stop": 590},
    {"market": "crypto", "symbol": "SOL", "quantity": 4, "mark": 140, "stop": 126,
     "token_type": "blue-chip"}
  ]
}

Stops do not guarantee the exit price: gaps and thin books can fill worse.
Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

MARKETS = ("kalshi", "stocks", "crypto")
DEFAULT_LIMITS = {
    "max_total_exposure_pct": 0.80,
    "max_single_position_pct": 0.10,
    "per_trade_pct_of_market": 0.02,
    "crypto_caps": {"blue-chip": 0.10, "mid-cap": 0.05, "small-cap": 0.02,
                    "micro": 0.005, "pumpfun": 0.005},
}
OK, WARN, BREACH = "OK", "WARN", "BREACH"


# ── Position math ───────────────────────────────────────────────────
@dataclass
class Line:
    """One row of the report: a position, or a Kalshi event."""
    market: str
    name: str
    deployed: float
    worst_case: float          # math.inf = unbounded
    cap_pct: float
    measure: str               # "deployed" or "worst case": what the cap applies to
    notes: list[str] = field(default_factory=list)


def _require(pos: dict, *keys: str) -> None:
    missing = [k for k in keys if k not in pos]
    if missing:
        raise ValueError(f"position {pos} is missing {', '.join(missing)}")


def kalshi_settlement_pnl(pos: dict, yes_wins: bool) -> float:
    """Net P&L at settlement for one Kalshi position, fees included."""
    n, p, fees = pos["contracts"], pos["price"], pos.get("fees", 0.0)
    side_wins = yes_wins if pos["side"] == "yes" else not yes_wins
    return (n * (1.0 - p) if side_wins else -n * p) - fees


def kalshi_event_worst_case(positions: list[dict], mutually_exclusive: bool,
                            covers_all_outcomes: bool) -> tuple[float, str]:
    """Largest possible loss across one event's positions. Returns (loss, scenario)."""
    if not mutually_exclusive:
        loss = sum(-kalshi_settlement_pnl(p, yes_wins=(p["side"] == "no")) for p in positions)
        return max(loss, 0.0), "every position loses (no exclusivity assumed)"
    tickers = sorted({p["ticker"] for p in positions})
    scenarios = [(f"{t} resolves YES", t) for t in tickers]
    if not covers_all_outcomes:
        scenarios.append(("none of the held brackets resolves YES", None))
    worst_loss, worst_name = -math.inf, ""
    for name, winner in scenarios:
        pnl = sum(kalshi_settlement_pnl(p, yes_wins=(p["ticker"] == winner)) for p in positions)
        if -pnl > worst_loss:
            worst_loss, worst_name = -pnl, name
    return max(worst_loss, 0.0), worst_name


def build_lines(portfolio: dict, limits: dict) -> list[Line]:
    lines: list[Line] = []
    events = portfolio.get("events", {})
    by_event: dict[str, list[dict]] = defaultdict(list)

    for pos in portfolio.get("positions", []):
        market = pos.get("market")
        if market not in MARKETS:
            raise ValueError(f"unknown market {market!r}; use one of {MARKETS}")
        if market == "kalshi":
            _require(pos, "ticker", "side", "contracts", "price")
            if pos["side"] not in ("yes", "no"):
                raise ValueError(f"{pos['ticker']}: side must be 'yes' or 'no'")
            if not 0 < pos["price"] < 1:
                raise ValueError(f"{pos['ticker']}: price is in dollars, 0.01-0.99")
            by_event[pos.get("event", pos["ticker"])].append(pos)
        elif market == "stocks":
            _require(pos, "symbol", "shares", "mark")
            shares, mark, stop = pos["shares"], pos["mark"], pos.get("stop")
            notes = []
            if shares >= 0:
                worst = shares * (mark if stop is None else max(mark - stop, 0.0))
                if stop is None:
                    notes.append("no stop: worst case is the full value")
            else:
                if stop is None:
                    worst = math.inf
                    notes.append("short with no stop: loss is unbounded")
                else:
                    worst = -shares * max(stop - mark, 0.0)
            lines.append(Line("stocks", pos["symbol"], abs(shares) * mark, worst,
                              limits["max_single_position_pct"], "deployed", notes))
        else:  # crypto
            _require(pos, "symbol", "quantity", "mark")
            qty, mark, stop = pos["quantity"], pos["mark"], pos.get("stop")
            if qty < 0:
                raise ValueError(f"{pos['symbol']}: crypto shorts are not supported")
            token_type = pos.get("token_type", "mid-cap")
            if token_type not in limits["crypto_caps"]:
                raise ValueError(f"{pos['symbol']}: token_type must be one of {list(limits['crypto_caps'])}")
            notes = [] if stop is not None else ["no stop: worst case is the full value"]
            worst = qty * (mark if stop is None else max(mark - stop, 0.0))
            lines.append(Line("crypto", f"{pos['symbol']} ({token_type})", qty * mark, worst,
                              limits["crypto_caps"][token_type], "deployed", notes))

    for event, plist in by_event.items():
        spec = events.get(event, {})
        me = bool(spec.get("mutually_exclusive", False))
        worst, scenario = kalshi_event_worst_case(plist, me, bool(spec.get("covers_all_outcomes", False)))
        deployed = sum(p["contracts"] * p["price"] + p.get("fees", 0.0) for p in plist)
        lines.append(Line("kalshi", event, deployed, worst,
                          limits["max_single_position_pct"], "worst case",
                          [f"{len(plist)} position(s); worst outcome: {scenario}"]))
    return lines


# ── Checks ──────────────────────────────────────────────────────────
@dataclass
class Check:
    name: str
    status: str
    detail: str


def _status(value: float, limit: float) -> str:
    if value > limit:
        return BREACH
    return WARN if value > 0.9 * limit else OK


def run_checks(portfolio: dict, lines: list[Line], limits: dict) -> list[Check]:
    budget = float(portfolio["budget"])
    allocations = portfolio.get("allocations", {})
    checks: list[Check] = []

    total_dep = sum(l.deployed for l in lines)
    lim = limits["max_total_exposure_pct"] * budget
    checks.append(Check("total deployed", _status(total_dep, lim),
                        f"${total_dep:,.2f} of ${lim:,.2f} allowed ({total_dep / budget:.1%} of budget)"))

    for market in MARKETS:
        dep = sum(l.deployed for l in lines if l.market == market)
        if market not in allocations:
            if dep > 0:
                checks.append(Check(f"{market} allocation", BREACH,
                                    f"${dep:,.2f} deployed but no allocation set"))
            continue
        lim = allocations[market] * budget
        checks.append(Check(f"{market} allocation", _status(dep, lim),
                            f"${dep:,.2f} of ${lim:,.2f} ({allocations[market]:.0%} of budget)"))

    for l in lines:
        value = l.worst_case if l.measure == "worst case" else l.deployed
        lim = l.cap_pct * budget
        checks.append(Check(f"size {l.name}", _status(value, lim),
                            f"{l.measure} ${value:,.2f} vs cap ${lim:,.2f} ({l.cap_pct:.1%})"))
        if math.isinf(l.worst_case):
            checks.append(Check(f"stop {l.name}", BREACH, "; ".join(l.notes)))

    total_worst = sum(l.worst_case for l in lines)
    max_loss = portfolio.get("max_loss")
    if max_loss is not None:
        st = BREACH if total_worst > max_loss else _status(total_worst, max_loss)
        checks.append(Check("total worst case vs max_loss", st,
                            f"${total_worst:,.2f} vs ${float(max_loss):,.2f}"
                            if not math.isinf(total_worst) else "unbounded (short without stop)"))
    return checks


def check_new_position(portfolio: dict, new_pos: dict, limits: dict) -> tuple[bool, list[str]]:
    """Pre-trade check: per-trade size, and no check may get worse to BREACH."""
    before = {c.name: c.status for c in run_checks(portfolio, build_lines(portfolio, limits), limits)}
    after_pf = dict(portfolio, positions=list(portfolio.get("positions", [])) + [new_pos])
    after_lines = build_lines(after_pf, limits)
    problems = [f"{c.name}: {c.detail}" for c in run_checks(after_pf, after_lines, limits)
                if c.status == BREACH and before.get(c.name) != BREACH]

    market = new_pos["market"]
    if market == "kalshi":
        cost = new_pos["contracts"] * new_pos["price"] + new_pos.get("fees", 0.0)
    elif market == "stocks":
        cost = abs(new_pos["shares"]) * new_pos["mark"]
    else:
        cost = new_pos["quantity"] * new_pos["mark"]
    alloc = portfolio.get("allocations", {}).get(market)
    if alloc is not None:
        lim = limits["per_trade_pct_of_market"] * alloc * float(portfolio["budget"])
        if cost > lim:
            problems.append(f"trade cost ${cost:,.2f} > {limits['per_trade_pct_of_market']:.0%} "
                            f"of the {market} allocation (${lim:,.2f})")
    return (not problems), problems


# ── Report ──────────────────────────────────────────────────────────
def fmt_money(x: float) -> str:
    return "unbounded" if math.isinf(x) else f"${x:,.2f}"


def print_report(portfolio: dict, lines: list[Line], checks: list[Check]) -> None:
    budget = float(portfolio["budget"])
    print("=" * 78)
    print(f"CROSS-MARKET EXPOSURE   budget ${budget:,.2f}")
    print("=" * 78)
    print(f"{'Market':<8} {'Position':<34} {'Deployed':>14} {'Worst case':>14}")
    print("-" * 78)
    for l in sorted(lines, key=lambda l: (MARKETS.index(l.market), l.name)):
        print(f"{l.market:<8} {l.name[:34]:<34} {fmt_money(l.deployed):>14} {fmt_money(l.worst_case):>14}")
        for n in l.notes:
            print(f"{'':<10}{n}")
    print("-" * 78)
    total_dep = sum(l.deployed for l in lines)
    total_worst = sum(l.worst_case for l in lines)
    print(f"{'TOTAL':<43} {fmt_money(total_dep):>14} {fmt_money(total_worst):>14}")
    if not math.isinf(total_worst):
        print(f"{'':<43} {total_dep / budget:>13.1%} {total_worst / budget:>13.1%}  of budget")
    print("\nCHECKS")
    for c in checks:
        print(f"  [{c.status:<6}] {c.name:<36} {c.detail}")
    worst = max((c.status for c in checks), key=[OK, WARN, BREACH].index, default=OK)
    print(f"\nOverall: {worst}")
    print("Stops do not guarantee the exit price; gaps and thin books can fill worse.")


def demo_portfolio() -> dict:
    return {
        "budget": 10_000, "max_loss": 2_000,
        "allocations": {"kalshi": 0.5, "stocks": 0.3, "crypto": 0.2},
        "events": {"KXHIGHNY-26DEC21": {"mutually_exclusive": True, "covers_all_outcomes": False}},
        "positions": [
            # Longshot fade: NO on three NYC high-temperature brackets of one day.
            {"market": "kalshi", "event": "KXHIGHNY-26DEC21", "ticker": "KXHIGHNY-26DEC21-B41",
             "side": "no", "contracts": 200, "price": 0.90, "fees": 0.0},
            {"market": "kalshi", "event": "KXHIGHNY-26DEC21", "ticker": "KXHIGHNY-26DEC21-B43",
             "side": "no", "contracts": 200, "price": 0.85, "fees": 0.0},
            {"market": "kalshi", "event": "KXHIGHNY-26DEC21", "ticker": "KXHIGHNY-26DEC21-B45",
             "side": "no", "contracts": 200, "price": 0.92, "fees": 0.0},
            # Model vs. market: one YES on a BTC bracket.
            {"market": "kalshi", "ticker": "KXBTC-26DEC2117-B98000", "side": "yes",
             "contracts": 300, "price": 0.22, "fees": 3.70},
            {"market": "stocks", "symbol": "SPY", "shares": 4, "mark": 600.0, "stop": 590.0},
            {"market": "stocks", "symbol": "TSLA", "shares": -2, "mark": 420.0},
            {"market": "crypto", "symbol": "SOL", "quantity": 6, "mark": 140.0, "stop": 126.0,
             "token_type": "blue-chip"},
            {"market": "crypto", "symbol": "BONK", "quantity": 4_000_000, "mark": 0.00002,
             "token_type": "micro"},
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="One-budget exposure across Kalshi, stocks and crypto")
    ap.add_argument("--demo", action="store_true", help="run on a demo portfolio")
    ap.add_argument("--input", help="portfolio JSON file")
    ap.add_argument("--new", help="JSON for a proposed position to pre-check")
    args = ap.parse_args()

    if args.input:
        with open(args.input) as f:
            portfolio = json.load(f)
    else:
        portfolio = demo_portfolio()
        print("Using demo portfolio (pass --input to use your own)\n")
    limits = {**DEFAULT_LIMITS, **portfolio.get("limits", {})}

    try:
        lines = build_lines(portfolio, limits)
        print_report(portfolio, lines, run_checks(portfolio, lines, limits))
        if args.new or not args.input:
            new = json.loads(args.new) if args.new else {
                "market": "kalshi", "ticker": "KXBTC-26DEC2117-B99000", "side": "yes",
                "contracts": 500, "price": 0.18, "fees": 4.0}
            ok, problems = check_new_position(portfolio, new, limits)
            print(f"\nPRE-TRADE CHECK {new.get('ticker') or new.get('symbol')}: "
                  f"{'ALLOWED' if ok else 'REJECTED'}")
            for p in problems:
                print(f"  - {p}")
    except ValueError as e:
        print(f"Input error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
