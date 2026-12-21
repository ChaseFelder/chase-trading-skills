#!/usr/bin/env python3
"""Live Kalshi venue with the same interface as PaperExchange. DRY RUN by default.

!! This places REAL orders with REAL money when (and only when) all of these hold:
!!   - LiveVenue(dry_run=False)
!!   - environment KALSHI_ALLOW_LIVE=1
!!   - KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH point at a production key
!! Wave 1 of the bot is paper only. Do not enable this until the strategy has
!! passed its paper gate in strategy-lifecycle and smoke_test.py has passed.

What it encodes (docs.kalshi.com, checked 2026-12-21; kalshi-stack's client):

  Orders: V2 only. POST /portfolio/events/orders. The legacy
  /portfolio/orders writes return 410 Gone. A V2 order is a bid or ask on the
  YES book with the YES price:
      BUY YES @ p  -> side "bid", price p
      BUY NO  @ q  -> side "ask", price 1 - q    (selling YES = buying NO)
  count and price are fixed-point strings; time_in_force and
  self_trade_prevention_type are required; post_only only with GTC.
  A 201 means accepted, not resting: read fill_count / remaining_count.

  Signing: KALSHI-ACCESS-KEY / -TIMESTAMP (ms) / -SIGNATURE, where the
  signature is RSA-PSS(SHA-256, MGF1-SHA-256, salt = digest length) over
  timestamp + METHOD + path, path WITHOUT the query string. Ed25519 keys sign
  the same message directly.

  Shards: crypto series live on exchange_index 2, most others on 0. Send no
  exchange_index on create (it auto-routes by ticker) and send market_ticker
  on every cancel so it auto-routes too. A cancel sent to the wrong shard
  returns 404 while the order is STILL RESTING.

  Truthful cancel: 200 -> "cancelled" (with how many were cancelled).
  404 -> read the order: executed -> "already_gone"/filled; canceled ->
  "already_gone"/cancelled; still resting or unreadable -> "failed" (do not
  re-place; the order may be live). Never treat a 404 as a cancel.

Usage:
    python kalshi_live.py --demo        # dry run: prints the signed request it would send

Dependencies: Python 3.9+, `cryptography` (already needed by kalshi-api).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paper_exchange import OrderIntent  # noqa: E402

API_ROOT = "https://external-api.kalshi.com"
PREFIX = "/trade-api/v2"


class LiveTradingDisabled(RuntimeError):
    pass


# ── Pure request building (tested offline) ──────────────────────────
def to_yes_book(side: str, price: float) -> tuple[str, float]:
    """Outcome-side buy -> (book_side, YES price)."""
    if side == "yes":
        return "bid", price
    if side == "no":
        return "ask", round(1.0 - price, 4)
    raise ValueError("side must be 'yes' or 'no'")


def fmt_price(p: float) -> str:
    return f"{p:.4f}"


def fmt_count(n: float) -> str:
    return f"{n:.2f}"


def order_payload(intent: OrderIntent, client_order_id: Optional[str] = None,
                  subaccount: int = 0) -> dict:
    intent.validate()
    book_side, yes_price = to_yes_book(intent.side, intent.price)
    coid = client_order_id or intent.client_order_id or f"{intent.strategy[:20]}-{uuid.uuid4().hex[:24]}"
    coid = re.sub(r"[^A-Za-z0-9_\-:+=/]", "-", coid)[:64]   # Kalshi's allowed characters
    body = {
        "ticker": intent.ticker,
        "client_order_id": coid,
        "side": book_side,
        "count": fmt_count(intent.count),
        "price": fmt_price(yes_price),
        "time_in_force": intent.time_in_force,
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": bool(intent.post_only),
        "cancel_order_on_pause": True,
        "subaccount": subaccount,
    }
    return body


def classify_cancel(status: int, cancel_body: dict, order_after: Optional[dict]) -> dict:
    """Map a cancel attempt (+ the follow-up order read on 404) to a truthful outcome."""
    if 200 <= status < 300:
        return {"outcome": "cancelled", "cancelled": float(cancel_body.get("reduced_by", 0) or 0)}
    if status == 404:
        st = (order_after or {}).get("status")
        if st == "executed":
            return {"outcome": "already_gone", "final_status": "filled"}
        if st == "canceled":
            return {"outcome": "already_gone", "final_status": "cancelled"}
        if st == "resting":
            return {"outcome": "failed", "reason": "404 but order still resting (wrong shard?)"}
        return {"outcome": "failed", "reason": "404 and the order could not be read; treat as possibly live"}
    return {"outcome": "failed", "reason": f"HTTP {status}: {cancel_body}"}


# ── Signing ─────────────────────────────────────────────────────────
class Signer:
    def __init__(self, key_id: str, key_path: str):
        from cryptography.hazmat.primitives import serialization
        self.key_id = key_id
        with open(os.path.expanduser(key_path), "rb") as fh:
            self.key = serialization.load_pem_private_key(fh.read(), password=None)

    def headers(self, method: str, path: str, ts_ms: Optional[int] = None) -> dict:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        ts = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
        msg = f"{ts}{method.upper()}{path.split('?')[0]}".encode()
        if isinstance(self.key, Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH),
                                hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}


def _urllib_transport(method: str, url: str, headers: dict, body: Optional[dict]) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw}


# ── Venue ───────────────────────────────────────────────────────────
@dataclass
class LiveOrderView:
    order_id: str
    ticker: str
    side: str
    price: int        # $0.0001 units of the OUTCOME side, like PaperOrder
    remaining: int    # hundredths


class LiveVenue:
    """place / cancel / cancel_all / resting_orders, shaped like PaperExchange."""

    def __init__(self, dry_run: bool = True, signer: Optional[Signer] = None,
                 transport: Callable = _urllib_transport, api_root: str = API_ROOT,
                 subaccount: int = 0):
        self.dry_run = dry_run
        self.signer = signer
        self.transport = transport
        self.api_root = api_root.rstrip("/")
        self.subaccount = subaccount
        self.positions: dict = {}           # exposure is read from the venue in live mode
        self._tickers: dict[str, str] = {}  # order_id -> ticker, for routed cancels
        self.sent: list[dict] = []          # every request built (dry run or not)

    @classmethod
    def from_env(cls, dry_run: bool = True) -> "LiveVenue":
        kid, kpath = os.environ.get("KALSHI_KEY_ID"), os.environ.get("KALSHI_PRIVATE_KEY_PATH")
        signer = Signer(kid, kpath) if kid and kpath else None
        return cls(dry_run=dry_run, signer=signer)

    def _request(self, method: str, path: str, body: Optional[dict] = None,
                 query: str = "") -> tuple[int, dict]:
        full = PREFIX + path
        rec = {"method": method, "path": full + query, "body": body}
        self.sent.append(rec)
        if self.dry_run:
            return 0, {"dry_run": True, **rec}
        if os.environ.get("KALSHI_ALLOW_LIVE") != "1":
            raise LiveTradingDisabled("set KALSHI_ALLOW_LIVE=1 to send live requests")
        if self.signer is None:
            raise LiveTradingDisabled("KALSHI_KEY_ID / KALSHI_PRIVATE_KEY_PATH not set")
        return self.transport(method, self.api_root + full + query,
                              self.signer.headers(method, full), body)

    def place(self, intent: OrderIntent) -> dict:
        body = order_payload(intent, subaccount=self.subaccount)
        status, resp = self._request("POST", "/portfolio/events/orders", body)
        if self.dry_run:
            return {"status": "dry_run", "request": resp}
        if status in (200, 201):
            oid = resp["order_id"]
            self._tickers[oid] = intent.ticker
            filled, remaining = float(resp.get("fill_count", 0)), float(resp.get("remaining_count", 0))
            st = "filled" if remaining == 0 and filled > 0 else ("resting" if remaining > 0 else "cancelled")
            return {"status": st, "order_id": oid, "filled": filled, "remaining": remaining,
                    "avg_fill_price": resp.get("average_fill_price"),
                    "client_order_id": resp.get("client_order_id")}
        return {"status": "rejected", "http": status, "reason": resp}

    def get_order(self, order_id: str) -> tuple[int, dict]:
        return self._request("GET", f"/portfolio/orders/{order_id}")

    def cancel(self, order_id: str, ticker: Optional[str] = None) -> dict:
        ticker = ticker or self._tickers.get(order_id)
        if not ticker:
            return {"outcome": "failed", "order_id": order_id,
                    "reason": "ticker unknown: a cancel without market_ticker cannot auto-route"}
        q = f"?market_ticker={ticker}&subaccount={self.subaccount}"
        status, body = self._request("DELETE", f"/portfolio/events/orders/{order_id}", query=q)
        if self.dry_run:
            return {"outcome": "dry_run", "order_id": order_id, "request": body}
        after = None
        if status == 404:
            time.sleep(0.5)                   # reads lag writes; give it a moment
            s2, b2 = self.get_order(order_id)
            after = b2.get("order") if s2 == 200 else None
        return {"order_id": order_id, **classify_cancel(status, body, after)}

    def resting_orders(self) -> list[LiveOrderView]:
        if self.dry_run:
            return []
        status, body = self._request("GET", "/portfolio/orders", query="?status=resting&limit=200")
        if status != 200:
            raise RuntimeError(f"cannot list resting orders: HTTP {status} {body}")
        out = []
        for o in body.get("orders", []):
            side = o.get("outcome_side") or o.get("side")
            yes_p = float(o.get("yes_price_dollars") or o.get("price_dollars") or 0)
            price = yes_p if side == "yes" else 1 - yes_p
            out.append(LiveOrderView(o["order_id"], o["ticker"], side, int(round(price * 10_000)),
                                     int(round(float(o.get("remaining_count_fp", 0)) * 100))))
            self._tickers[o["order_id"]] = o["ticker"]
        return out

    def cancel_all(self) -> list[dict]:
        """Cancel each resting order truthfully (one routed cancel per order)."""
        return [self.cancel(o.order_id, o.ticker) for o in self.resting_orders()]


def run_demo() -> None:
    v = LiveVenue(dry_run=True)
    intent = OrderIntent("KXHIGHNY-26DEC21-B44.5", "no", 0.93, 1, strategy="smoke",
                         client_order_id="smoke-test-1")
    print("BUY NO 1 @ $0.93, post-only, as a V2 order (dry run, nothing sent):")
    print(json.dumps(v.place(intent)["request"], indent=2))
    print("\nTruthful cancel outcomes:")
    for st, after in ((200, None), (404, {"status": "executed"}), (404, {"status": "canceled"}),
                      (404, {"status": "resting"}), (404, None), (500, None)):
        print(f"  HTTP {st}, order now {after and after['status']}:",
              classify_cancel(st, {"reduced_by": "1.00"} if st == 200 else {}, after))


def main() -> None:
    p = argparse.ArgumentParser(description="Live Kalshi venue (dry run by default)")
    p.add_argument("--demo", action="store_true")
    p.parse_args()
    run_demo()


if __name__ == "__main__":
    main()
