#!/usr/bin/env python3
"""Is the bracket model calibrated, and does it beat the market? Out of sample.

For every settled range event of a series in the kalshi-history store:

  decision time T and inputs, no look-ahead
    crypto (KXBTC, KXETH)   T = close - hours_before. Spot = Coinbase hourly
                            close at T (candle starting T - 1h). Vol = realized
                            vol of the 168 hourly returns before T, or Deribit
                            DVOL at T (--vol-source dvol).
    index (KXINX, KXNASDAQ100)  T = the previous session's close. Spot = the
                            previous event's settled value (Kalshi's own
                            expiration_value), vol = Cboe VIX / VXN close of
                            that day, horizon one session. The market mid is
                            read one hour after the event lists (overnight),
                            when the cash index is still at that close.
  model probabilities from bracket_probs.py, scored against Kalshi's `result`
  market probabilities = as-of candle mid at T, where both quotes exist

Metrics: event log loss (-ln p of the bracket that won), per-bracket Brier
score, reliability table (predicted vs observed in probability bins), and the
same Brier for the market mid on the same brackets.

Out of sample: months are sorted; the last --holdout-months are held out. On
the earlier months the script picks the vol multiplier k (grid 0.50 to 2.00)
and the model (normal or variance-matched t) with the lowest log loss, then
reports those choices on the holdout months it never saw. A model that only
beats the market in-sample has not beaten it.

Usage:
    python calibrate.py --demo
    python calibrate.py --series KXINX --db data/kalshi_history.sqlite
    python calibrate.py --series KXBTC --event-hour 17 --hours-before 6 --vol-source dvol

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
SKILLS = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SKILLS / "kalshi-history" / "scripts"))

from bracket_probs import bracket_probs, horizon_years, log_model  # noqa: E402
import kalshi_store as store  # noqa: E402

KIND = {"KXBTC": "crypto", "KXETH": "crypto", "KXINX": "index", "KXNASDAQ100": "index"}
CBOE_FOR = {"KXINX": "VIX", "KXNASDAQ100": "VXN"}
K_GRID = [round(0.5 + 0.05 * i, 2) for i in range(31)]
EPS = 1e-6


# ── scoring ─────────────────────────────────────────────────────────
def log_loss(p_win: float) -> float:
    return -math.log(min(1 - EPS, max(EPS, p_win)))


def reliability(pairs: list[tuple[float, int]], edges=(0, .02, .05, .1, .2, .35, .5, .65, .8, 1.0001)):
    out = []
    for lo, hi in zip(edges, edges[1:]):
        b = [(p, o) for p, o in pairs if lo <= p < hi]
        if b:
            out.append({"bin": f"{lo:.2f}-{min(hi, 1):.2f}", "n": len(b),
                        "mean_p": round(sum(p for p, _ in b) / len(b), 4),
                        "observed": round(sum(o for _, o in b) / len(b), 4)})
    return out


def score(events: list[dict], k: float, kind: str, nu: float = 5.0) -> dict:
    """events: prepared dicts with markets, result, spot, vol, years (or mu/sd)."""
    ll, pairs, mkt = [], [], []
    for e in events:
        model = log_model(e["spot"], e["vol"] * k, e["years"], kind, nu)
        probs = bracket_probs(e["markets"], model)
        p_win = sum(r["p_model"] for r in probs if e["result"][r["ticker"]] == "yes")
        ll.append(log_loss(p_win))
        for r in probs:
            o = 1 if e["result"][r["ticker"]] == "yes" else 0
            pairs.append((r["p_model"], o))
            mid = e["mids"].get(r["ticker"])
            if mid is not None:
                mkt.append((r["p_model"], mid, o))
    brier = sum((p - o) ** 2 for p, o in pairs) / len(pairs) if pairs else None
    out = {"events": len(events), "log_loss": round(sum(ll) / len(ll), 4) if ll else None,
           "brier": round(brier, 5) if brier is not None else None,
           "reliability": reliability(pairs)}
    if mkt:
        out["vs_market"] = {"brackets": len(mkt),
                            "model_brier": round(sum((p - o) ** 2 for p, _, o in mkt) / len(mkt), 5),
                            "market_brier": round(sum((m - o) ** 2 for _, m, o in mkt) / len(mkt), 5)}
    return out


def fit(train: list[dict]) -> tuple[str, float, float]:
    best = None
    for kind in ("normal", "t"):
        for k in K_GRID:
            s = score(train, k, kind)["log_loss"]
            if best is None or s < best[2]:
                best = (kind, k, s)
    return best


def split_months(events: list[dict], holdout: int) -> tuple[list, list]:
    months = sorted({e["month"] for e in events})
    if len(months) <= holdout:
        raise SystemExit(f"need more than {holdout} month(s) of events, have {months}")
    hold = set(months[-holdout:])
    return [e for e in events if e["month"] not in hold], [e for e in events if e["month"] in hold]


# ── inputs ──────────────────────────────────────────────────────────
def asof_mid(con, ticker: str, t: float, period: int = 60) -> Optional[float]:
    row = con.execute("SELECT yes_bid_close, yes_ask_close FROM candles WHERE ticker=? AND period=? "
                      "AND end_ts<=? ORDER BY end_ts DESC LIMIT 1", (ticker, period, int(t))).fetchone()
    if not row or row[0] is None or row[1] is None or row[0] <= 0 or row[1] >= 1:
        return None
    return (row[0] + row[1]) / 2


def load_events(con, series: str, event_hour: Optional[int] = None) -> list[dict]:
    """Settled partition events with complete yes/no results, oldest first."""
    from kalshi_public import event_partition
    by = defaultdict(list)
    for r in con.execute("SELECT * FROM markets WHERE series_ticker=? ORDER BY close_time", (series,)):
        by[r["event_ticker"]].append(dict(r))
    out = []
    for ev, ms in by.items():
        if any(m["result"] not in ("yes", "no") for m in ms):
            continue
        if sum(m["result"] == "yes" for m in ms) != 1 or not event_partition(ms)["is_partition"]:
            continue
        close = max(m["close_time"] for m in ms)
        if event_hour is not None:
            from bracket_probs import NY
            if datetime.fromtimestamp(close, tz=NY).hour != event_hour:
                continue
        out.append({"event": ev, "close": close, "markets": ms,
                    "result": {m["ticker"]: m["result"] for m in ms},
                    "value": next((m["expiration_value"] for m in ms
                                   if m["expiration_value"] is not None), None)})
    return sorted(out, key=lambda e: e["close"])


class CoinbaseHours:
    """Hourly closes by candle END time, fetched once for the whole study."""

    def __init__(self, product: str, start: float, end: float, fetch=None):
        import vol_inputs as vi
        fetch = fetch or vi.coinbase_candles
        self.close: dict[int, float] = {}
        t = int(start) // 3600 * 3600
        while t < end:
            rows = fetch(product, 3600, t, min(t + 299 * 3600, int(end) + 3600))
            for r in rows:
                self.close[int(r[0]) + 3600] = float(r[4])
            t += 299 * 3600
            time.sleep(0.15)
        self.ts = sorted(self.close)

    def at(self, t: float) -> Optional[float]:
        return self.close.get(int(t) // 3600 * 3600)

    def realized(self, t: float, hours: int = 168) -> Optional[float]:
        end = int(t) // 3600 * 3600
        xs = [self.close.get(end - 3600 * i) for i in range(hours, -1, -1)]
        if any(x is None for x in xs):
            return None
        rets = [math.log(b / a) for a, b in zip(xs, xs[1:])]
        m = sum(rets) / len(rets)
        return math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(24 * 365)


def dvol_series(currency: str, start: float, end: float) -> dict[int, float]:
    import vol_inputs as vi
    out, t = {}, int(start) // 3600 * 3600
    while t < end:
        stop = min(t + 900 * 3600, int(end) + 3600)
        url = (f"{vi.DERIBIT}/get_volatility_index_data?currency={currency}"
               f"&start_timestamp={t * 1000}&end_timestamp={stop * 1000}&resolution=3600")
        for ts, _o, _h, _l, c in json.loads(vi._get(url))["result"]["data"]:
            out[int(ts // 1000)] = c / 100
        t = stop
        time.sleep(0.15)
    return out


def prepare_crypto(con, events, series, hours_before, vol_source, fetch=None) -> list[dict]:
    product = {"KXBTC": "BTC-USD", "KXETH": "ETH-USD"}[series]
    t0 = min(e["close"] for e in events) - hours_before * 3600 - 8 * 86400
    t1 = max(e["close"] for e in events)
    cb = CoinbaseHours(product, t0, t1, fetch)
    dv = dvol_series(product[:3], t0, t1) if vol_source == "dvol" else {}
    out = []
    for e in events:
        t = e["close"] - hours_before * 3600
        spot = cb.at(t)
        if vol_source == "dvol":
            hour = int(t) // 3600 * 3600
            vol = dv.get(hour - 3600)      # DVOL candle that started an hour before T closed at T
        else:
            vol = cb.realized(t)
        if spot is None or vol is None:
            continue
        settle = datetime.fromtimestamp(e["close"], tz=timezone.utc)
        out.append(dict(e, t=t, spot=spot, vol=vol,
                        years=horizon_years(datetime.fromtimestamp(t, tz=timezone.utc), settle, "crypto"),
                        mids={m["ticker"]: asof_mid(con, m["ticker"], t) for m in e["markets"]},
                        month=settle.strftime("%Y-%m")))
    return out


def prepare_index(con, events, series, cboe_text: Optional[str] = None) -> list[dict]:
    import vol_inputs as vi
    vix = vi.cboe_history(cboe_text if cboe_text is not None
                          else vi._get(vi.CBOE.format(CBOE_FOR[series])).decode())
    out = []
    for prev, e in zip(events, events[1:]):
        if prev["value"] is None:
            continue
        t = prev["close"]
        day = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
        vol = vix.get(day)
        settle = datetime.fromtimestamp(e["close"], tz=timezone.utc)
        years = horizon_years(datetime.fromtimestamp(t, tz=timezone.utc), settle, "equity")
        if vol is None or years <= 0 or years > 1.5 / 252:   # skip gaps (missing days)
            continue
        # Next-day index markets usually list overnight, after the previous close. The
        # market is read an hour after listing; the latest CASH index value is still the
        # previous close then (the market may know overnight futures: a handicap for the
        # model, never look-ahead for it).
        t_quote = max(t, min(m["open_time"] for m in e["markets"]) + 3600)
        out.append(dict(e, t=t, spot=prev["value"], vol=vol, years=years,
                        mids={m["ticker"]: asof_mid(con, m["ticker"], t_quote)
                              for m in e["markets"]},
                        month=settle.strftime("%Y-%m")))
    return out


def run(events: list[dict], holdout: int) -> dict:
    train, hold = split_months(events, holdout)
    kind, k, _ = fit(train)
    return {"train_months": sorted({e["month"] for e in train}),
            "holdout_months": sorted({e["month"] for e in hold}),
            "fitted": {"model": kind, "vol_multiplier": k},
            "train": score(train, k, kind),
            "holdout": score(hold, k, kind),
            "holdout_unfitted_normal_k1": score(hold, 1.0, "normal")}


def print_report(r: dict) -> None:
    print(f"train {r['train_months']}  holdout {r['holdout_months']}")
    print(f"fitted on train: model {r['fitted']['model']}, vol x{r['fitted']['vol_multiplier']}")
    for name in ("train", "holdout", "holdout_unfitted_normal_k1"):
        s = r[name]
        line = f"  {name:28} events {s['events']:4}  log loss {s['log_loss']}  brier {s['brier']}"
        if "vs_market" in s:
            v = s["vs_market"]
            line += (f"  | on {v['brackets']} quoted brackets: model {v['model_brier']} "
                     f"vs market {v['market_brier']}")
        print(line)
    print("  holdout reliability (predicted vs observed):")
    for b in r["holdout"]["reliability"]:
        print(f"    {b['bin']:>10}  n {b['n']:5}  mean p {b['mean_p']:.3f}  observed {b['observed']:.3f}")


def demo_events() -> list[dict]:
    """Synthetic: outcomes drawn from the model itself with true vol 1.2x the input."""
    import random
    rng = random.Random(7)
    events = []
    for i in range(240):
        spot, vol, years = 45000.0, 0.5, 6 / (365 * 24)
        true = spot * math.exp(-0.5 * (vol * 1.2) ** 2 * years +
                               vol * 1.2 * math.sqrt(years) * rng.gauss(0, 1))
        ev = f"KXBTC-DEMO{i:03d}"
        ms = [{"ticker": f"{ev}-LO", "strike_type": "less", "floor_strike": None, "cap_strike": 44000.0}]
        for lo in range(44000, 46000, 250):
            ms.append({"ticker": f"{ev}-B{lo}", "strike_type": "between", "floor_strike": float(lo),
                       "cap_strike": lo + 249.99})
        ms.append({"ticker": f"{ev}-HI", "strike_type": "greater", "floor_strike": 45999.99,
                   "cap_strike": None})
        v = round(true, 2)
        res = {}
        for m in ms:
            from kalshi_public import yes_wins
            res[m["ticker"]] = "yes" if yes_wins(m["strike_type"], m["floor_strike"],
                                                 m["cap_strike"], v) else "no"
        month = f"2026-{9 + i // 60:02d}"
        events.append({"event": ev, "markets": ms, "result": res, "spot": spot, "vol": vol,
                       "years": years, "mids": {}, "month": month})
    return events


def main() -> None:
    p = argparse.ArgumentParser(description="Out-of-sample calibration of the bracket model")
    p.add_argument("--series", choices=sorted(KIND))
    p.add_argument("--db", default=store.DEFAULT_DB)
    p.add_argument("--event-hour", type=int, help="crypto: only events closing at this New York hour (17 = daily)")
    p.add_argument("--hours-before", type=float, default=6.0, help="crypto decision time")
    p.add_argument("--vol-source", choices=["realized", "dvol"], default="realized")
    p.add_argument("--holdout-months", type=int, default=1)
    p.add_argument("--json")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()
    if args.demo:
        print("Demo: 240 synthetic events whose true vol is 1.2x the input vol")
        r = run(demo_events(), 1)
        print_report(r)
        return
    if not args.series:
        p.error("--series is required (or --demo)")
    con = store.connect(args.db)
    events = load_events(con, args.series, args.event_hour)
    if not events:
        sys.exit("no settled partition events in the store; run kalshi-history fetch first")
    if KIND[args.series] == "crypto":
        events = prepare_crypto(con, events, args.series, args.hours_before, args.vol_source)
    else:
        events = prepare_index(con, events, args.series)
    if not events:
        sys.exit("no events with inputs")
    r = run(events, args.holdout_months)
    print_report(r)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(r, fh, indent=2)


if __name__ == "__main__":
    main()
