#!/usr/bin/env python3
"""Model probabilities for every bracket of a Kalshi range event.

The settlement value X at time T is modelled as

    log space (prices: BTC, ETH, S&P 500, Nasdaq-100)
        ln X = ln S + m + s * Z,   s = sigma_annual * sqrt(T_years),   m = -s^2 / 2
    level space (temperatures, anything forecast as a number)
        X = mu + sd * Z

with Z either standard normal or a Student-t with nu degrees of freedom
SCALED TO UNIT VARIANCE (Z = t_nu * sqrt((nu - 2) / nu), nu > 2), so the
t model has the same variance as the normal one and only moves probability
from the shoulders into the centre and the tails. m = -s^2/2 makes the
log-normal forecast a martingale (E[X] = S); for the t model the same m is
used as a centring choice (a t has no finite exponential moment), which
differs from "median = spot" by s^2/2, a few hundredths of a percent at
daily horizons.

Bracket probabilities use each market's own strike rule through
kalshi_public.settle_interval (between = floor..cap inclusive, greater =
above floor, less = below cap), on the event's settlement grid, so the
intervals tile the line and an event's probabilities sum to 1.

CDFs are stdlib: the normal via math.erf; the Student-t via the regularized
incomplete beta function (Lentz continued fraction, Numerical Recipes 6.4),
checked against textbook quantiles in the tests.

Horizon:
    crypto   calendar time, T = seconds / (365 * 86400)  (DVOL and realized
             crypto vol are annualized on 365 days)
    equity   trading time, T = remaining regular-session minutes (Mon-Fri,
             9:30-16:00 New York) / (252 * 390). VIX and VXN are 30-calendar-day
             implied vols; sigma_daily = VIX / sqrt(252) is the usual
             conversion that puts the variance on trading days. Exchange
             holidays are not excluded.

Usage:
    python bracket_probs.py --demo
    python bracket_probs.py --event KXBTC-26DEC2117 --spot 45500 --vol 0.55
    python bracket_probs.py --event KXINX-26DEC21H1600 --spot 7480 --vol 0.17 --basis equity --model t --nu 5
    python bracket_probs.py --event KXHIGHNY-26DEC22 --space level --mu 44 --sd 2.5

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "kalshi-history" / "scripts"))
from kalshi_public import event_partition, fp, parse_time, settle_interval  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - tzdata missing
    NY = None


# ── distributions ───────────────────────────────────────────────────
def norm_cdf(z: float) -> float:
    if z == math.inf:
        return 1.0
    if z == -math.inf:
        return 0.0
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta (modified Lentz)."""
    tiny, eps = 1e-300, 1e-15
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            return h
    raise ArithmeticError("incomplete beta did not converge")


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta I_x(a, b)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    ln_front = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                + a * math.log(x) + b * math.log1p(-x))
    front = math.exp(ln_front)
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, nu: float) -> float:
    """Student-t CDF with nu degrees of freedom."""
    if t == math.inf:
        return 1.0
    if t == -math.inf:
        return 0.0
    x = nu / (nu + t * t)
    tail = 0.5 * betainc(nu / 2.0, 0.5, x)
    return 1.0 - tail if t > 0 else tail


@dataclass
class Model:
    """Distribution of the settlement value. kind 'normal' or 't'; space 'log' or 'level'.
    log:   center = spot S, scale = s (log-return sd over the horizon)
    level: center = mu, scale = sd (same units as the value)"""
    kind: str = "normal"
    space: str = "log"
    center: float = 0.0
    scale: float = 1.0
    nu: float = 5.0

    def __post_init__(self):
        if self.kind not in ("normal", "t"):
            raise ValueError("kind must be normal or t")
        if self.space not in ("log", "level"):
            raise ValueError("space must be log or level")
        if self.scale <= 0:
            raise ValueError("scale must be > 0")
        if self.kind == "t" and self.nu <= 2:
            raise ValueError("variance-matched t needs nu > 2")
        if self.space == "log" and self.center <= 0:
            raise ValueError("log space needs a positive spot")

    def _z_cdf(self, z: float) -> float:
        if self.kind == "normal":
            return norm_cdf(z)
        # Z = T * sqrt((nu-2)/nu)  =>  P(Z <= z) = F_t(z * sqrt(nu/(nu-2)))
        return t_cdf(z * math.sqrt(self.nu / (self.nu - 2.0)), self.nu)

    def cdf(self, x: float) -> float:
        if x == math.inf:
            return 1.0
        if x == -math.inf:
            return 0.0
        if self.space == "level":
            return self._z_cdf((x - self.center) / self.scale)
        if x <= 0:
            return 0.0
        m = -0.5 * self.scale ** 2
        return self._z_cdf((math.log(x / self.center) - m) / self.scale)

    def prob(self, lo: float, hi: float) -> float:
        return max(0.0, self.cdf(hi) - self.cdf(lo))


# ── horizon ─────────────────────────────────────────────────────────
def trading_minutes(start: datetime, end: datetime) -> float:
    """Regular-session minutes (Mon-Fri 9:30-16:00 New York) between two instants."""
    if NY is None:
        raise RuntimeError("zoneinfo/tzdata unavailable; pass --years instead")
    if end <= start:
        return 0.0
    total = 0.0
    day = start.astimezone(NY).date()
    last = end.astimezone(NY).date()
    while day <= last:
        if day.weekday() < 5:
            o = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY)
            c = datetime(day.year, day.month, day.day, 16, 0, tzinfo=NY)
            lo, hi = max(o, start), min(c, end)
            if hi > lo:
                total += (hi - lo).total_seconds() / 60.0
        day += timedelta(days=1)
    return total


def horizon_years(now: datetime, settle: datetime, basis: str = "crypto") -> float:
    if basis == "crypto":
        return max(0.0, (settle - now).total_seconds()) / (365.0 * 86400.0)
    if basis == "equity":
        return trading_minutes(now, settle) / (252.0 * 390.0)
    raise ValueError("basis must be crypto or equity")


def describe_horizon(years: float, basis: str) -> str:
    if basis == "equity":
        return f"{years * 252 * 390:.0f} regular-session minutes"
    return f"{years * 365 * 24:.2f} hours"


def log_model(spot: float, vol_annual: float, years: float, kind: str = "normal",
              nu: float = 5.0) -> Model:
    if years <= 0:
        raise ValueError("horizon is zero: the event has settled or the session is over")
    return Model(kind, "log", spot, vol_annual * math.sqrt(years), nu)


# ── brackets ────────────────────────────────────────────────────────
def bracket_probs(markets: list[dict], model: Model, tick=None) -> list[dict]:
    """Probability of YES for every market of one event. Raises on events that
    are not partitions (nested 'above X' ladders do not sum to 1)."""
    part = event_partition(markets, tick)
    if not part["is_partition"]:
        raise ValueError(f"not a partition: gaps {part['gaps']} overlaps {part['overlaps']}")
    tick = part["tick"]
    out = []
    for m in markets:
        lo, hi = settle_interval(m["strike_type"], m.get("floor_strike"), m.get("cap_strike"), tick)
        out.append({"ticker": m["ticker"], "strike_type": m["strike_type"],
                    "floor_strike": m.get("floor_strike"), "cap_strike": m.get("cap_strike"),
                    "lo": lo, "hi": hi, "p_model": model.prob(lo, hi)})
    out.sort(key=lambda r: r["lo"])
    return out


def demo_markets() -> list[dict]:
    """A KXBTC-style event: tails plus $500 brackets around 45,500."""
    ev = "KXBTC-26DEC2117"
    ms = [{"ticker": f"{ev}-T43999.99", "strike_type": "less", "floor_strike": None,
           "cap_strike": 44000.0}]
    for lo in range(44000, 47000, 500):
        ms.append({"ticker": f"{ev}-B{lo + 250}", "strike_type": "between",
                   "floor_strike": float(lo), "cap_strike": lo + 499.99})
    ms.append({"ticker": f"{ev}-T46999.99", "strike_type": "greater", "floor_strike": 46999.99,
               "cap_strike": None})
    return ms


def print_probs(rows: list[dict]) -> None:
    total = 0.0
    for r in rows:
        total += r["p_model"]
        print(f"  {r['ticker']:32} [{r['lo']:>12.3f}, {r['hi']:>12.3f})  p = {r['p_model']:.4f}")
    print(f"  sum = {total:.6f}")


def main() -> None:
    p = argparse.ArgumentParser(description="Model probabilities for Kalshi range brackets")
    p.add_argument("--event", help="event ticker (markets fetched from Kalshi, keyless)")
    p.add_argument("--space", choices=["log", "level"], default="log")
    p.add_argument("--model", choices=["normal", "t"], default="normal")
    p.add_argument("--nu", type=float, default=5.0)
    p.add_argument("--spot", type=float, help="log space: current underlying")
    p.add_argument("--vol", type=float, help="log space: annualized vol, e.g. 0.55")
    p.add_argument("--basis", choices=["crypto", "equity"], default="crypto")
    p.add_argument("--years", type=float, help="override the horizon")
    p.add_argument("--mu", type=float, help="level space: forecast mean")
    p.add_argument("--sd", type=float, help="level space: forecast sd")
    p.add_argument("--demo", action="store_true")
    args = p.parse_args()

    if args.demo:
        ms = demo_markets()
        years = 6 / (365 * 24)
        for kind in ("normal", "t"):
            print(f"Demo: BTC spot 45,500, vol 55%, 6h to settle, {kind} model")
            print_probs(bracket_probs(ms, log_model(45500, 0.55, years, kind)))
        print("Demo: NYC high, forecast 44F, sd 2.5F, whole-degree settlement")
        ev = "KXHIGHNY-26DEC22"
        wx = [{"ticker": f"{ev}-T40", "strike_type": "less", "cap_strike": 40},
              *[{"ticker": f"{ev}-B{a}.5", "strike_type": "between", "floor_strike": a,
                 "cap_strike": a + 1} for a in range(40, 48, 2)],
              {"ticker": f"{ev}-T47", "strike_type": "greater", "floor_strike": 47}]
        print_probs(bracket_probs(wx, Model("normal", "level", 44, 2.5)))
        return
    if not args.event:
        p.error("--event is required (or --demo)")
    from kalshi_public import PublicClient
    client = PublicClient()
    ms = client.event(args.event)["markets"]
    if args.space == "level":
        if args.mu is None or args.sd is None:
            p.error("level space needs --mu and --sd")
        model = Model(args.model, "level", args.mu, args.sd, args.nu)
    else:
        if args.spot is None or args.vol is None:
            p.error("log space needs --spot and --vol (see vol_inputs.py)")
        settle = max(parse_time(m["close_time"]) for m in ms)
        years = args.years or horizon_years(datetime.now(timezone.utc), settle, args.basis)
        model = log_model(args.spot, args.vol, years, args.model, args.nu)
        print(f"{args.event}: settles {settle.isoformat()}, horizon {describe_horizon(years, args.basis)}, "
              f"s = {model.scale:.5f}")
    rows = bracket_probs(ms, model)
    by = {m["ticker"]: m for m in ms}
    for r in rows:
        m = by[r["ticker"]]
        r["yes_bid"], r["yes_ask"] = fp(m.get("yes_bid_dollars")), fp(m.get("yes_ask_dollars"))
    print_probs(rows)


if __name__ == "__main__":
    main()
