#!/usr/bin/env python3
"""Keyless Kalshi market-data client and the contract math every Kalshi skill shares.

Kalshi's market-data GETs are public: markets, events, series, trades,
order books, candlesticks and the historical archive need no API key.
This module is the one place the wave-1 Kalshi skills talk to them.

  - pacing from Kalshi's own X-RateLimit-* headers, backoff on 429
  - cursor pagination (stops on an empty cursor, dedupes by key)
  - live vs historical routing: markets, candles and trades older than
    GET /historical/cutoff exist only under /historical/...
  - fixed-point parsing: "0.4200" dollars and "13.00" contracts
  - settlement predicates by strike_type, used to cross-check Kalshi's
    own `result` (never to replace it)

Verified against docs.kalshi.com and live responses on 2026-12-21. Kalshi
has changed hosts and schemas before; if a call starts failing, re-check
https://docs.kalshi.com/llms.txt first.

Usage:
    python kalshi_public.py --demo                 # offline: settlement math
    python kalshi_public.py market KXHIGHNY-26DEC19-B40.5
    python kalshi_public.py cutoff

Dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Callable, Iterator, Optional

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"   # recommended host
USER_AGENT = "kalshi-history/1.0"
MAX_LIMIT = 1000                                         # /markets, /markets/trades
SETTLED_RESULTS = ("yes", "no")                          # "scalar" and "" are not binary


class KalshiHTTPError(RuntimeError):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} for {url}: {body[:300]}")
        self.status, self.url, self.body = status, url, body


# ── HTTP ────────────────────────────────────────────────────────────
class PublicClient:
    """GET-only client for Kalshi's public endpoints.

    Pacing: every response carries X-RateLimit-Remaining / -Cost / -Reset for
    the bucket it was charged to. When the bucket cannot cover another request
    of the same cost we sleep until it refills. 429s back off exponentially
    (Kalshi sends no Retry-After). Unauthenticated limits are separate from
    keyed ones and were ~600 tokens with list calls costing 50-100 on
    2026-12-21, i.e. a few requests a second.
    """

    def __init__(self, base_url: str = BASE_URL, max_retries: int = 6,
                 timeout: float = 20.0, min_interval: float = 0.05,
                 opener: Optional[Callable] = None, sleep: Callable[[float], None] = time.sleep):
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.timeout = timeout
        self.min_interval = min_interval
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self._next_ok = 0.0
        self.requests = 0

    def _url(self, path: str, params: Optional[dict]) -> str:
        q = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        for k, v in list(q.items()):
            if isinstance(v, bool):
                q[k] = "true" if v else "false"
        return f"{self.base_url}{path}" + (f"?{urllib.parse.urlencode(q, doseq=True)}" if q else "")

    def _pace(self, headers) -> None:
        try:
            remaining = float(headers.get("X-RateLimit-Remaining"))
            cost = float(headers.get("X-RateLimit-Cost"))
            reset = float(headers.get("X-RateLimit-Reset"))
            limit = float(headers.get("X-RateLimit-Limit"))
        except (TypeError, ValueError):
            self._next_ok = time.monotonic() + self.min_interval
            return
        wait = self.min_interval
        if remaining < cost and limit > remaining:
            # bucket refills linearly to `limit` over `reset` seconds
            wait = max(wait, reset * (cost - remaining) / (limit - remaining))
        self._next_ok = time.monotonic() + wait

    def get(self, path: str, params: Optional[dict] = None) -> dict:
        url = self._url(path, params)
        backoff = 1.0
        for attempt in range(self.max_retries + 1):
            delay = self._next_ok - time.monotonic()
            if delay > 0:
                self._sleep(delay)
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": USER_AGENT})
            try:
                self.requests += 1
                with self._open(req, timeout=self.timeout) as resp:
                    self._pace(resp.headers)
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace") if hasattr(e, "read") else ""
                if e.code == 429 or e.code >= 500:
                    if attempt == self.max_retries:
                        raise KalshiHTTPError(e.code, url, body) from None
                    self._pace(e.headers or {})
                    self._sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                raise KalshiHTTPError(e.code, url, body) from None
            except (urllib.error.URLError, TimeoutError):
                if attempt == self.max_retries:
                    raise
                self._sleep(backoff)
                backoff = min(backoff * 2, 30.0)
        raise RuntimeError("unreachable")

    def paginate(self, path: str, key: str, params: Optional[dict] = None,
                 max_pages: Optional[int] = None) -> Iterator[dict]:
        """Yield items under `key` across pages; stop when the cursor is empty.

        A cursor Kalshi cannot decode silently restarts at page one, so we
        stop if a cursor repeats instead of looping forever.
        """
        params = dict(params or {})
        seen_cursors: set[str] = set()
        pages = 0
        while True:
            data = self.get(path, params)
            for item in data.get(key) or []:
                yield item
            pages += 1
            cursor = data.get("cursor") or ""
            if not cursor or cursor in seen_cursors or (max_pages and pages >= max_pages):
                return
            seen_cursors.add(cursor)
            params["cursor"] = cursor

    # ── endpoints ──
    def cutoff(self) -> dict:
        """GET /historical/cutoff -> {field: datetime} (UTC)."""
        return {k: parse_time(v) for k, v in self.get("/historical/cutoff").items()}

    def series(self, series_ticker: str) -> dict:
        return self.get(f"/series/{series_ticker}")["series"]

    def market(self, ticker: str, historical: Optional[bool] = None) -> Optional[dict]:
        """One market; tries live then historical unless told which."""
        order = [False, True] if historical is None else [historical]
        for hist in order:
            path = f"/historical/markets/{ticker}" if hist else f"/markets/{ticker}"
            try:
                return self.get(path)["market"]
            except KalshiHTTPError as e:
                if e.status != 404:
                    raise
        return None

    def event(self, event_ticker: str) -> dict:
        """GET /events/{t}?with_nested_markets=true -> event with `markets`.
        Nested markets older than the cutoff are dropped by Kalshi; callers
        that need them must also read /historical/markets?event_ticker=."""
        d = self.get(f"/events/{event_ticker}", {"with_nested_markets": True})
        ev = d["event"]
        ev.setdefault("markets", d.get("markets", []))
        return ev

    def orderbook(self, ticker: str, depth: Optional[int] = None) -> dict:
        return parse_orderbook(self.get(f"/markets/{ticker}/orderbook", {"depth": depth}))

    def orderbooks(self, tickers: list[str]) -> dict[str, dict]:
        """Many books at once (GET /markets/orderbooks, up to 100 per call).
        Unknown tickers come back as empty books, not errors."""
        out: dict[str, dict] = {}
        for i in range(0, len(tickers), 100):
            data = self.get("/markets/orderbooks", {"tickers": tickers[i:i + 100]})
            for ob in data.get("orderbooks") or []:
                out[ob["ticker"]] = parse_orderbook({"orderbook_fp": ob.get("orderbook_fp")})
        return out


# ── Parsing ─────────────────────────────────────────────────────────
def parse_time(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    if "." in s:                           # trim nanoseconds Python can't parse
        head, rest = s.split(".", 1)
        frac, tz = rest[:-6], rest[-6:]
        s = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def to_epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def fp(value, default: Optional[float] = None) -> Optional[float]:
    """Parse a fixed-point string ("0.4200", "13.00") or number; None stays default."""
    if value is None or value == "":
        return default
    return float(value)


def parse_orderbook(resp: dict) -> dict:
    """Normalize GET /markets/{t}/orderbook to
    {"yes": [(price, count), ...], "no": [...]} sorted best (highest) FIRST.

    The current response is {"orderbook_fp": {"yes_dollars": [[p, n], ...],
    "no_dollars": [...]}} sorted ascending (best bid LAST). The legacy
    {"orderbook": {"yes": [[cents, n]]}} shape is accepted too.
    """
    if "orderbook_fp" in resp:
        ob = resp["orderbook_fp"] or {}
        yes, no = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        conv = lambda rows: [(float(p), float(n)) for p, n in rows]
    else:
        ob = resp.get("orderbook") or {}
        yes, no = ob.get("yes") or [], ob.get("no") or []
        conv = lambda rows: [(p / 100.0, float(n)) for p, n in rows]      # legacy = cents
    return {"yes": sorted(conv(yes), reverse=True), "no": sorted(conv(no), reverse=True)}


def top_of_book(book: dict) -> dict:
    """Best bids and the asks they imply (Kalshi books hold bids only).
    yes_ask = 1 - best_no_bid; no_ask = 1 - best_yes_bid. Missing side -> None."""
    yb = book["yes"][0][0] if book["yes"] else None
    nb = book["no"][0][0] if book["no"] else None
    return {"yes_bid": yb, "no_bid": nb,
            "yes_ask": None if nb is None else round(1.0 - nb, 4),
            "no_ask": None if yb is None else round(1.0 - yb, 4)}


def parse_trade(t: dict) -> dict:
    """Normalize one trade. `taker_outcome_side` replaced the deprecated
    `taker_side` (same meaning: the outcome the taker is now long)."""
    side = t.get("taker_outcome_side") or t.get("taker_side")
    yes_price = fp(t.get("yes_price_dollars"))
    if yes_price is None and t.get("yes_price") is not None:     # legacy cents
        yes_price = t["yes_price"] / 100.0
    count = fp(t.get("count_fp"), fp(t.get("count")))
    return {"trade_id": t["trade_id"], "ticker": t["ticker"],
            "ts": parse_time(t["created_time"]).timestamp(),
            "yes_price": yes_price, "count": count, "taker_side": side,
            "is_block": bool(t.get("is_block_trade", False))}


# ── Settlement math ─────────────────────────────────────────────────
def _d(x) -> Decimal:
    return Decimal(str(x))


def yes_wins(strike_type: str, floor, cap, value) -> Optional[bool]:
    """Would `value` settle this market YES? Mirrors Kalshi's rules text:

        between            floor <= value <= cap   (both ends inclusive)
        greater            value >  floor
        greater_or_equal   value >= floor
        less               value <  cap
        less_or_equal      value <= cap

    Returns None for strike types this function does not model (functional,
    custom, structured). Use it to CROSS-CHECK Kalshi's `result`, never to
    replace it: settlement is whatever Kalshi says.
    """
    if value is None:
        return None
    v = _d(value)
    if strike_type == "between":
        return _d(floor) <= v <= _d(cap)
    if strike_type == "greater":
        return v > _d(floor)
    if strike_type == "greater_or_equal":
        return v >= _d(floor)
    if strike_type == "less":
        return v < _d(cap)
    if strike_type == "less_or_equal":
        return v <= _d(cap)
    return None


def settle_interval(strike_type: str, floor, cap, tick) -> Optional[tuple[float, float]]:
    """The YES region as a half-open real interval [lo, hi) for a settlement
    value published on a grid of `tick` (1 for whole degrees, 0.01 for cents).

    A grid value v counts for every real x in [v - tick/2, v + tick/2), so the
    intervals of one event's brackets tile the line exactly (probabilities sum
    to 1). With tick=1 this is the half-degree continuity correction; with
    tick -> 0 it is the plain [floor, cap]. Unbounded ends are +-inf.
    """
    t = _d(tick)
    if t <= 0:
        raise ValueError("tick must be > 0")
    half = t / 2

    def first_ge(x):   # smallest grid value >= x
        return (_d(x) / t).to_integral_value(ROUND_CEILING) * t

    def last_le(x):    # largest grid value <= x
        return (_d(x) / t).to_integral_value(ROUND_FLOOR) * t

    inf = float("inf")
    if strike_type == "between":
        lo, hi = first_ge(floor), last_le(cap)
        return (float(lo - half), float(hi + half)) if lo <= hi else None
    if strike_type == "greater":
        lo = last_le(floor) + t                      # first grid value > floor
        return (float(lo - half), inf)
    if strike_type == "greater_or_equal":
        return (float(first_ge(floor) - half), inf)
    if strike_type == "less":
        hi = first_ge(cap) - t                       # last grid value < cap
        return (-inf, float(hi + half))
    if strike_type == "less_or_equal":
        return (-inf, float(last_le(cap) + half))
    return None


def infer_tick(markets: list[dict]) -> Decimal:
    """Settlement grid for one event, from the finest strike it quotes.
    Whole-degree weather strikes (40, 41) give 1; S&P caps like 7524.9999
    give 0.0001; BTC caps like 55749.99 give 0.01. Brackets then tile."""
    places = 0
    for m in markets:
        for k in ("floor_strike", "cap_strike"):
            v = m.get(k)
            if v is not None:
                exp = _d(v).normalize().as_tuple().exponent
                places = max(places, -exp if isinstance(exp, int) and exp < 0 else 0)
    return Decimal(1).scaleb(-places)


def event_partition(markets: list[dict], tick=None) -> dict:
    """Do one event's markets form a partition (exactly one can resolve YES)?

    Returns {"is_partition", "gaps", "overlaps", "tick", "intervals"}. Range
    events (weather highs, KXBTC/KXETH/KXINX/KXNASDAQ100 ranges) should be
    partitions; "above X" ladders (nested thresholds) are not, and must not
    be summed into an overround or treated as mutually exclusive.
    """
    tick = _d(tick) if tick is not None else infer_tick(markets)
    iv = []
    for m in markets:
        r = settle_interval(m.get("strike_type", ""), m.get("floor_strike"),
                            m.get("cap_strike"), tick)
        if r is None:
            return {"is_partition": False, "gaps": [], "overlaps": [], "tick": str(tick),
                    "intervals": [], "reason": f"{m.get('ticker')}: unmodelled strike_type"}
        iv.append((r[0], r[1], m.get("ticker")))
    iv.sort()
    gaps, overlaps = [], []
    eps = float(tick) * 1e-6
    if not iv or iv[0][0] != float("-inf"):
        gaps.append(("-inf", iv[0][0] if iv else None))
    for (a0, a1, at), (b0, b1, bt) in zip(iv, iv[1:]):
        if b0 > a1 + eps:
            gaps.append((a1, b0))
        elif b0 < a1 - eps:
            overlaps.append((at, bt))
    if iv and iv[-1][1] != float("inf"):
        gaps.append((iv[-1][1], "inf"))
    return {"is_partition": not gaps and not overlaps, "gaps": gaps, "overlaps": overlaps,
            "tick": str(tick), "intervals": iv}


def check_result(market: dict) -> dict:
    """Cross-check a settled market: does `expiration_value` under its
    strike_type reproduce Kalshi's `result`? A mismatch means OUR reading of
    the contract is wrong (the bracket off-by-one that once produced a
    +1640% phantom backtest), not that Kalshi is."""
    res = market.get("result")
    predicted = yes_wins(market.get("strike_type", ""), market.get("floor_strike"),
                         market.get("cap_strike"), fp(market.get("expiration_value")))
    if res not in SETTLED_RESULTS or predicted is None:
        return {"status": "unchecked", "result": res, "predicted": predicted}
    ok = (res == "yes") == predicted
    return {"status": "ok" if ok else "MISMATCH", "result": res,
            "predicted": "yes" if predicted else "no"}


# ── CLI ─────────────────────────────────────────────────────────────
def run_demo() -> None:
    print("Settlement predicates (KXHIGHNY-26DEC19, high was 41F):")
    ev = [("T40", "less", None, 40), ("B40.5", "between", 40, 41),
          ("B42.5", "between", 42, 43), ("T47", "greater", 47, None)]
    for name, st, f, c in ev:
        print(f"  {name:6} {st:8} floor={f} cap={c}: YES={yes_wins(st, f, c, 41)}"
              f"  interval(tick=1)={settle_interval(st, f, c, 1)}")
    print("S&P bracket grid (tick 0.01): B7512 [7500, 7524.9999] ->",
          settle_interval("between", 7500, 7524.9999, "0.01"))
    print("  greater 7524.9999 ->", settle_interval("greater", 7524.9999, None, "0.01"))


def main() -> None:
    p = argparse.ArgumentParser(description="Keyless Kalshi market data")
    p.add_argument("--demo", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    m = sub.add_parser("market", help="print one market (live, else historical)")
    m.add_argument("ticker")
    sub.add_parser("cutoff", help="print the historical cutoff timestamps")
    b = sub.add_parser("book", help="print a market's order book top")
    b.add_argument("ticker")
    args = p.parse_args()
    if args.demo or args.cmd is None:
        run_demo()
        return
    c = PublicClient()
    if args.cmd == "market":
        mk = c.market(args.ticker)
        if mk is None:
            sys.exit(f"{args.ticker}: not found live or historical")
        print(json.dumps({k: mk.get(k) for k in (
            "ticker", "event_ticker", "status", "result", "strike_type", "floor_strike",
            "cap_strike", "expiration_value", "close_time", "yes_sub_title")}, indent=2))
        print("cross-check:", check_result(mk))
    elif args.cmd == "cutoff":
        for k, v in c.cutoff().items():
            print(f"{k:36} {v.isoformat() if v else None}")
    elif args.cmd == "book":
        bk = c.orderbook(args.ticker)
        print(json.dumps({"top": top_of_book(bk), "yes": bk["yes"][:5], "no": bk["no"][:5]}, indent=2))


if __name__ == "__main__":
    main()
