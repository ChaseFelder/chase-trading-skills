#!/usr/bin/env python3
"""Replay the longshot fade on recorded Kalshi data, with the methodology guards.

For every settled partition event in the kalshi-history store:
  1. decision at T = close - hours_before. Quotes are the AS-OF candle
     (last candle with end_ts <= T): no look-ahead.
  2. the same scan and ladder code the live strategy uses picks brackets
     (YES mid in band) and sizes post-only NO bids under the event loss cap.
  3. the bids are fed every recorded print from T until the pull time
     (close - pull_minutes) through the same PaperExchange the paper bot
     uses. Book depth at T is not in the store, so the queue ahead of each
     bid is an assumption (`--queue-ahead`, default 0 = front of the queue,
     the optimistic UPPER BOUND).
  4. unfilled remainder is cancelled at the pull time; fills settle on
     Kalshi's official result. Fees from each series' fee type.

Guards reported (prediction-market-live-ops, kalshi-stack backtest/evaluate.py):
  - chronological holdout: first 70% of days vs last 30%; an edge must be
    positive on BOTH, not just on the total
  - per-day P&L and the share of profit from the top 1% / top 5 events
  - implied vs observed YES hits on FILLED brackets, with the probability of
    seeing that few hits if prices were fair (Poisson-binomial): the
    pre-registered falsification line for the fade
  - adverse selection: YES hit rate on filled vs unfilled candidate brackets

Treat every number as an upper bound. A positive replay earns a paper run,
nothing more.

Usage:
    python replay_fade.py --db data/kalshi_history.sqlite --series KXHIGHNY --hours-before 12
    python replay_fade.py --demo

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SKILLS / "kalshi-execution-stack" / "scripts"))
sys.path.insert(0, str(SKILLS / "kalshi-history" / "scripts"))

from build_ladder import LadderConfig, build_ladder  # noqa: E402
from scan_events import ScanConfig, scan_event  # noqa: E402
from paper_exchange import PaperExchange  # noqa: E402
from kalshi_public import event_partition  # noqa: E402
import kalshi_store as store  # noqa: E402


# ── guards ──────────────────────────────────────────────────────────
def poisson_binomial_cdf(probs: list[float], k: int) -> float:
    """P(at most k successes) for independent trials with these probabilities."""
    dist = [1.0]
    for p in probs:
        nxt = [0.0] * (len(dist) + 1)
        for i, v in enumerate(dist):
            nxt[i] += v * (1 - p)
            nxt[i + 1] += v * p
        dist = nxt
    return sum(dist[:k + 1])


def top_share(pnls: list[float], top_n: int) -> float:
    pos = sum(v for v in pnls if v > 0)
    if pos <= 0:
        return 0.0
    return sum(v for v in sorted(pnls, reverse=True)[:top_n] if v > 0) / pos


def split_days(days: list[str], frac: float = 0.7) -> tuple[set, set]:
    ds = sorted(set(days))
    if len(ds) < 2:
        return set(ds), set()
    cut = max(1, int(len(ds) * frac))
    return set(ds[:cut]), set(ds[cut:])


# ── replay ──────────────────────────────────────────────────────────
def asof_quotes(con, tickers: list[str], t: float, period: int) -> dict:
    out = {}
    for tk in tickers:
        row = con.execute("SELECT yes_bid_close, yes_ask_close FROM candles WHERE ticker=? "
                          "AND period=? AND end_ts<=? ORDER BY end_ts DESC LIMIT 1",
                          (tk, period, int(t))).fetchone()
        out[tk] = (row[0], row[1]) if row else (None, None)
    return out


def replay_event(con, event: str, hours_before: float, pull_minutes: float, period: int,
                 scan_cfg: ScanConfig, ladder_cfg: LadderConfig, queue_ahead: float,
                 fee_params) -> Optional[dict]:
    rows = [dict(r) for r in store.event_markets(con, event)]
    if not rows or any(r["result"] not in ("yes", "no") for r in rows):
        return None
    if not event_partition(rows)["is_partition"]:
        return None
    close = max(r["close_time"] for r in rows)
    t_dec, t_pull = close - hours_before * 3600, close - pull_minutes * 60
    quotes = asof_quotes(con, [r["ticker"] for r in rows], t_dec, period)
    markets = []
    for r in rows:
        b, a = quotes[r["ticker"]]
        markets.append({"ticker": r["ticker"], "event_ticker": event, "strike_type": r["strike_type"],
                        "floor_strike": r["floor_strike"], "cap_strike": r["cap_strike"],
                        "yes_bid_dollars": b, "yes_ask_dollars": a,
                        "close_time": datetime.fromtimestamp(close, tz=timezone.utc).isoformat()})
    now = datetime.fromtimestamp(t_dec, tz=timezone.utc)
    scan = asdict(scan_event(event, markets, now, scan_cfg))
    result = {r["ticker"]: r["result"] for r in rows}
    day = datetime.fromtimestamp(close, tz=timezone.utc).strftime("%Y-%m-%d")
    base = {"event": event, "day": day, "candidates": [c["ticker"] for c in scan["candidates"]],
            "orders": [], "fills": {}, "pnl": 0.0, "premium": 0.0}
    if not scan["selected"]:
        return base
    ladder = build_ladder(scan, ladder_cfg, series=event.split("-")[0])
    if not ladder["intents"]:
        return base
    t = [t_dec]
    ex = PaperExchange(starting_cash=1e9, clock=lambda: t[0], fee_params=fee_params)
    for i in ladder["intents"]:
        # unknown depth at T: show `queue_ahead` contracts at our price, nothing else
        ex.update_book(i.ticker, {"yes": [], "no": [(i.price, queue_ahead)] if queue_ahead else []})
        r = ex.place(i)
        base["orders"].append({"ticker": i.ticker, "price": i.price, "count": i.count,
                               "status": r["status"]})
    tickers = [i.ticker for i in ladder["intents"]]
    q = ("SELECT ticker, ts, yes_price, count, taker_side FROM trades WHERE ticker IN "
         f"({','.join('?' * len(tickers))}) AND ts>=? AND ts<? ORDER BY ts")
    for tk, ts, yp, n, side in con.execute(q, tickers + [t_dec, t_pull]):
        t[0] = ts
        ex.on_trade(tk, yp, n, side, ts)
    t[0] = t_pull
    ex.cancel_all()
    for pos in ex.open_positions(ladder_cfg.strategy):
        base["fills"][pos["ticker"]] = {"contracts": pos["contracts"], "price": round(pos["price"], 4),
                                        "fees": pos["fees"], "result": result[pos["ticker"]]}
        base["premium"] += pos["contracts"] * pos["price"]
    for tk in {p["ticker"] for p in ex.open_positions(ladder_cfg.strategy)}:
        ex.settle(tk, result[tk])
    base["pnl"] = ex.summary(ladder_cfg.strategy)["realized_pnl"]
    base["results"] = {tk: result[tk] for tk in base["candidates"]}
    return base


def report(events: list[dict]) -> dict:
    traded = [e for e in events if e["fills"]]
    pnls = [e["pnl"] for e in traded]
    prem = sum(e["premium"] for e in traded)
    ordered = sum(o["count"] for e in events for o in e["orders"] if o["status"] == "resting")
    filled = sum(f["contracts"] for e in traded for f in e["fills"].values())
    by_day = defaultdict(float)
    for e in traded:
        by_day[e["day"]] += e["pnl"]
    train, hold = split_days([e["day"] for e in traded])
    half = lambda ds: {"events": sum(1 for e in traded if e["day"] in ds),
                       "pnl": round(sum(e["pnl"] for e in traded if e["day"] in ds), 2),
                       "ev_per_premium_dollar": round(
                           sum(e["pnl"] for e in traded if e["day"] in ds) /
                           max(1e-9, sum(e["premium"] for e in traded if e["day"] in ds)), 4)}
    # fill-conditioned hits: each filled bracket is a bet that YES does not happen
    probs, hits = [], 0
    for e in traded:
        for tk, f in e["fills"].items():
            probs.append(1 - f["price"])           # YES probability implied by our NO price
            hits += f["result"] == "yes"
    unfilled = [(tk, r) for e in events for tk, r in e.get("results", {}).items()
                if tk not in e["fills"]]
    filled_br = [(tk, f["result"]) for e in traded for tk, f in e["fills"].items()]
    rate = lambda xs: (sum(r == "yes" for _, r in xs) / len(xs)) if xs else None
    return {
        "events_scanned": len(events), "events_traded": len(traded),
        "total_pnl": round(sum(pnls), 2), "premium": round(prem, 2),
        "ev_per_premium_dollar": round(sum(pnls) / prem, 4) if prem else None,
        "fill_rate": round(filled / ordered, 4) if ordered else None,
        "holdout": {"train": half(train), "holdout": half(hold),
                    "both_positive": half(train)["pnl"] > 0 and half(hold)["pnl"] > 0},
        "per_day": {k: round(v, 2) for k, v in sorted(by_day.items())},
        "top_1pct_share": round(top_share(pnls, max(1, len(pnls) // 100)), 3),
        "top_5_share": round(top_share(pnls, 5), 3),
        "yes_hits": {"filled_brackets": len(probs), "implied": round(sum(probs), 2),
                     "observed": hits,
                     "p_at_most_observed_if_fair": round(poisson_binomial_cdf(probs, hits), 4)
                     if probs else None},
        "adverse_selection": {"yes_rate_filled": rate(filled_br),
                              "yes_rate_unfilled_candidates": rate(unfilled)},
        "caveat": "print replay of passive fills is an UPPER BOUND; queue ahead assumed",
    }


def print_report(r: dict) -> None:
    print(json.dumps({k: v for k, v in r.items() if k != "per_day"}, indent=2))
    print("per-day P&L:", r["per_day"])


def demo_db(path: str) -> None:
    """Two synthetic weather events with candles, trades and results."""
    con = store.connect(path)
    for d, yes_bracket in (("26DEC01", "B42.5"), ("26DEC02", "B44.5")):
        ev = f"KXHIGHNY-{d}"
        close = 1_796_000_000 + (0 if d.endswith("01") else 86400)
        rows = [("T40", "less", None, 40, 0.03, 0.05), ("B40.5", "between", 40, 41, 0.10, 0.13),
                ("B42.5", "between", 42, 43, 0.40, 0.43), ("B44.5", "between", 44, 45, 0.30, 0.33),
                ("B46.5", "between", 46, 47, 0.12, 0.15), ("T47", "greater", 47, None, 0.0, 0.04)]
        ms = []
        for s, st, f, c, b, a in rows:
            tk = f"{ev}-{s}"
            ms.append({"ticker": tk, "event_ticker": ev, "strike_type": st, "floor_strike": f,
                       "cap_strike": c, "result": "yes" if s == yes_bracket else "no",
                       "status": "finalized", "open_time": "2026-11-28T00:00:00Z",
                       "close_time": datetime.fromtimestamp(close, tz=timezone.utc).isoformat()})
            store.upsert_candles(con, tk, 60, [{"end_period_ts": close - 13 * 3600,
                                                "yes_bid": {"close_dollars": str(b)},
                                                "yes_ask": {"close_dollars": str(a)}, "price": {}}])
            if s in ("B40.5", "B46.5"):   # takers buy YES through our NO bids
                store.upsert_trades(con, [{"trade_id": f"{tk}-1", "ticker": tk, "ts": close - 6 * 3600,
                                           "yes_price": round(a + 0.01, 2), "count": 50.0,
                                           "taker_side": "yes", "is_block": False}])
        store.upsert_markets(con, ms, "demo")
    con.commit()


def main() -> None:
    p = argparse.ArgumentParser(description="Replay the longshot fade with guards")
    p.add_argument("--db", default=store.DEFAULT_DB)
    p.add_argument("--series", nargs="+")
    p.add_argument("--start", help="first close date YYYY-MM-DD")
    p.add_argument("--end", help="close date (exclusive) YYYY-MM-DD")
    p.add_argument("--hours-before", type=float, default=12.0)
    p.add_argument("--pull-minutes", type=float, default=30.0)
    p.add_argument("--period", type=int, default=60, choices=[1, 60, 1440])
    p.add_argument("--band", nargs=2, type=float, default=[0.05, 0.20])
    p.add_argument("--budget", type=float, default=1000.0)
    p.add_argument("--event-risk-pct", type=float, default=0.02)
    p.add_argument("--max-order-notional", type=float, default=20.0)
    p.add_argument("--queue-ahead", type=float, default=0.0,
                   help="contracts assumed ahead of each bid (0 = optimistic upper bound)")
    p.add_argument("--json", help="write full per-event results here")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()

    if args.demo:
        import tempfile
        args.db = str(Path(tempfile.mkdtemp()) / "demo.sqlite")
        demo_db(args.db)
        args.series = ["KXHIGHNY"]
    if not args.series:
        p.error("--series is required (or --demo)")
    con = store.connect(args.db)
    fee_cache = {r["series_ticker"]: {"fee_type": r["fee_type"] or "quadratic",
                                      "fee_multiplier": r["fee_multiplier"] or 1.0}
                 for r in con.execute("SELECT * FROM series")}
    fee_params = lambda s: fee_cache.get(s, {"fee_type": "quadratic", "fee_multiplier": 1.0})
    scan_cfg = ScanConfig(args.band[0], args.band[1], min_hours=0.0, max_hours=1e9)
    ladder_cfg = LadderConfig(band_lo=args.band[0], band_hi=args.band[1],
                              max_order_notional=args.max_order_notional,
                              event_loss_cap=args.event_risk_pct * args.budget)
    day = lambda s: datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    sql = (f"SELECT DISTINCT event_ticker FROM markets WHERE series_ticker IN "
           f"({','.join('?' * len(args.series))})")
    params: list = list(args.series)
    if args.start:
        sql += " AND close_time >= ?"
        params.append(day(args.start))
    if args.end:
        sql += " AND close_time < ?"
        params.append(day(args.end))
    events = []
    for (ev,) in con.execute(sql + " ORDER BY close_time", params).fetchall():
        r = replay_event(con, ev, args.hours_before, args.pull_minutes, args.period,
                         scan_cfg, ladder_cfg, args.queue_ahead, fee_params)
        if r is not None:
            events.append(r)
    if not events:
        sys.exit("no settled partition events with data; fetch markets, candles and trades first")
    r = report(events)
    print_report(r)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump({"report": r, "events": events}, fh, indent=2)


if __name__ == "__main__":
    main()
