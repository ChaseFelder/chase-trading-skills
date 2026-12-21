---
name: kalshi-execution-stack
description: One order path for Kalshi strategies, paper or live. Honest paper exchange (post-only maker orders fill only when real trades reach them, with queue position), keyless live-data feed, safety rails and one-budget exposure checks in front of every order, per-series fees, and a dry-run-by-default V2 live client with truthful cancels, a $0.01 smoke test and a rate-limit probe.
---

# Kalshi Execution Stack

One way to place, track and cancel Kalshi orders, with the lessons from the
plugin authors' live campaign built in. Strategies produce `OrderIntent`s;
the `Executor` runs them through the rails and places them on a venue:

```
strategy ──OrderIntent──► Executor ──► safety_rails.pre_batch / check_order   (prediction-market-live-ops)
                                  ──► cross_market_exposure.check_new_position (risk-management)
                                  ──► PaperExchange  (paper_exchange.py)  ◄── RestFeed (public books, trades, results)
                                   or LiveVenue      (kalshi_live.py, dry run by default)
```

Paper and live take the same intents and return the same result shape, so
promoting a strategy is a configuration change, never a rewrite.

> **Wave 1 is paper only.** `LiveVenue` sends nothing unless it is built with
> `dry_run=False` **and** `KALSHI_ALLOW_LIVE=1` **and** API keys are set.
> Do not enable it before the strategy passes its paper gate in
> `strategy-lifecycle` and `smoke_test.py` passes.

> Cross-references: `kalshi-api` (auth, conventions), `kalshi-history`
> (the public client and data this builds on), `prediction-market-live-ops`
> (the doctrine and `safety_rails.py`), `risk-management`
> (`cross_market_exposure.py`), `kalshi-longshot-fade` and
> `kalshi-bracket-pricer` (strategies that use it).

---

## Why a Python paper exchange instead of kalshi-stack's mirror

kalshi-stack (MIT, by the plugin's authors) ships a Rust market mirror with
a paper exchange. Its fill semantics are the right ones and this skill copies
them. But the mirror was built for **15-minute crypto rounds**: it purges any
resting order older than 15.5 minutes, freezes order entry in the last two
seconds of every quarter hour, hard-codes per-strategy position caps, and its
WebSocket feed needs API keys. A longshot-fade ladder on a daily weather or
index event rests for hours, so the mirror would silently drop it. Use the
mirror for 15-minute crypto work (`references/kalshi-stack-setup.md`); use
`paper_exchange.py` for everything else.

---

## Paper fill rules (`paper_exchange.py`)

| Situation | What happens |
|---|---|
| Post-only order would cross the book | rejected `post_only_cross` (as Kalshi does) |
| Post-only order rests | joins the BACK of the queue: `queue_ahead` = size displayed at its price |
| Print strictly through its price | fills, up to the print's size |
| Print at its price | eats `queue_ahead` first; only the overflow fills it |
| Displayed size at its price shrinks | `queue_ahead` is capped at what is displayed |
| Taker order (`post_only=False`) | walks the opposite bids in the latest book; rest rests (GTC) or cancels (IOC) |
| Market finalizes | settled on Kalshi's `result`: $1.00 per winning contract |

Which prints reach which orders (Kalshi books are bids only):
**BUY NO at q** fills on prints with `taker_side = yes` at YES price ≥ 1 − q;
**BUY YES at p** fills on prints with `taker_side = no` at YES price ≤ p.

Accounting is integer-exact ($0.0001 prices, 0.01-contract counts). Every
placement, rejection, fill (tagged `maker`/`taker`), cancel and settlement
goes to an append-only JSONL ledger; state survives restarts.

**Paper P&L of a maker strategy is an upper bound.** The prints that reach a
resting order are an adversely selected slice of the tape (a dust book that
scored +125% on prints went 0-for-78 live). Paper earns the right to a live
micro-probe; it does not predict live results.

Scope: buy and hold to settlement, which is what the wave-1 strategies do.
No early exits or amends; cancel and re-place.

---

## Fees (`kalshi_fees.py`)

Each series carries `fee_type` and `fee_multiplier` (`GET /series/{ticker}`):

| fee_type | Taker fee per fill | Maker fee |
|---|---|---|
| `quadratic` | round_up(0.07 × mult × C × P × (1 − P)) | none |
| `quadratic_with_maker_fees` | same | 0.25 × the taker formula |
| `quadratic_with_combo_maker_fees` | same | 0.5 × the taker formula |
| `flat` | Specific Trading Fees Table | not modelled (raises) |

Rounding: the schedule rounds up to the cent; Kalshi actually rounds direct
members' balances to $0.0001 with a per-order rebate accumulator. Use
`precision=0.0001` for realistic paper accounting (default in the paper
exchange) and `0.01` for conservative edge gates. On 2026-12-21 KXBTC, KXETH,
KXINX, KXNASDAQ100 and KXHIGHNY were all `quadratic` ×1: **makers pay no
fee**. Check again before trading; Kalshi schedules fee changes
(`GET /series/fee_changes`).

> `kalshi-api/scripts/kalshi_orderbook.py` used `0.07 × (1 − P)` until this
> change; it now uses the quadratic formula above (cent rounding, taker only).
> `kalshi_fees.py` remains the one to use: it reads each series' fee type.

---

## Live order path (`kalshi_live.py`, dry run by default)

Checked against docs.kalshi.com on 2026-12-21:

- **Writes are V2 only**: `POST /portfolio/events/orders`. The legacy
  `/portfolio/orders` writes (and the `count_fp` / `yes_price_dollars` body
  documented in `kalshi-api`) return **410 Gone**.
- A V2 order is a `bid` or `ask` on the **YES book** at the **YES price**:
  BUY YES @ p → `bid` @ p; BUY NO @ q → `ask` @ 1 − q.
- `count` and `price` are fixed-point strings; `time_in_force` and
  `self_trade_prevention_type` are required; `post_only` only with GTC.
  A 201 means accepted, not resting: read `remaining_count`.
- Create without `exchange_index` (auto-routes by ticker); cancel with
  `market_ticker` (auto-routes). A cancel on the wrong shard returns **404
  while the order is still resting**.
- **Truthful cancel**: 200 → `cancelled`; 404 → read the order:
  `executed` → `already_gone`/filled, `canceled` → `already_gone`/cancelled,
  still resting or unreadable → `failed` (do not re-place).
- Signing: RSA-PSS (SHA-256, salt = digest length) or Ed25519 over
  `timestamp_ms + METHOD + path` without the query string.

`smoke_test.py`: the 1-contract round trip (place a post-only YES bid at
$0.01, verify resting, cancel, verify canceled). Required before any live
strategy. `rate_probe.py`: reads `/account/limits` and
`/account/endpoint_costs`, and optionally measures 429 onset with dust-order
bursts that it then cancels. Both are dry runs unless `--live`, the
`KALSHI_ALLOW_LIVE=1` gate and keys are all present, and both ask you to
type the ticker before sending anything.

---

## Quick Start (paper)

```python
import sys; sys.path.insert(0, "skills/kalshi-execution-stack/scripts")
from paper_exchange import PaperExchange, OrderIntent
from paper_feed import RestFeed
from executor import Executor
from kalshi_fees import series_fee_params
from safety_rails import RailConfig, SafetyRails      # path added by executor import

ex = PaperExchange(state_file="paper/state.json", ledger_file="paper/ledger.jsonl",
                   starting_cash=1000, fee_params=series_fee_params)
feed = RestFeed(ex)
rails = SafetyRails(RailConfig(budget=1000, max_loss=150, max_order_notional=20,
                               halt_file="paper/HALT", state_file="paper/rails.json",
                               ledger_file="paper/rails.jsonl"))
exe = Executor(ex, rails)

tk = "KXHIGHNY-26DEC22-B44.5"
feed.watch([tk]); feed.refresh_books()                 # post-only needs the current book
print(exe.submit([OrderIntent(tk, "no", 0.90, 5, strategy="fade", series="KXHIGHNY")],
                 equity=1000))
feed.step()                                            # call on a timer: books, prints, settlements
```

```bash
cd skills/kalshi-execution-stack/scripts
python paper_exchange.py --demo          # fill rules walk-through
python executor.py --demo                # rails: caps, halt file, cancel-all
python paper_feed.py --demo              # feed step with a fake client
python kalshi_fees.py --demo             # fee table
python kalshi_live.py --demo             # the V2 request it would send; cancel outcomes
python smoke_test.py --ticker <ticker>   # dry run of the $0.01 round trip
```

---

## Validation done for this skill

- Unit tests `tests/test_kalshi_execution_stack.py`: fee formula and
  rounding (incl. the $1.7500 boundary), post-only cross rejection, queue
  position, through-price and at-price fills, prints before the order was
  placed, taker book walk and IOC, settlement P&L, truthful cancel of a filled
  order, state reload, executor rails (caps, halt file cancel-all), V2 payload
  mapping (BUY NO @ q → ask @ 1 − q), signature verifies with the public key,
  cancel classification, and the live gate refusing to send.
- `paper_feed.py --once` run against live Kalshi data.
- Not exercised against the live venue (wave 1 is paper only): the live
  client, smoke test and rate probe. Run `smoke_test.py --live` first when
  wave 3 starts.

---

## Files

### Scripts
- `scripts/paper_exchange.py` — paper venue with honest maker fills, queue position, taker walk, settlement, ledger
- `scripts/paper_feed.py` — `RestFeed`: public books, trade sweep, settlements into the paper exchange
- `scripts/executor.py` — rails + exposure check + venue, the single order path
- `scripts/kalshi_fees.py` — fees from series `fee_type` / `fee_multiplier`
- `scripts/kalshi_live.py` — V2 live venue, signer, truthful cancel (dry run by default)
- `scripts/smoke_test.py` — $0.01 live round trip (dry run by default)
- `scripts/rate_probe.py` — account limits and 429-onset measurement (dry run by default)

### References
- `references/kalshi-stack-setup.md` — building and running kalshi-stack's mirror for 15-minute crypto markets, and its limits
- `references/order-lifecycle.md` — V2 order, cancel and error semantics the live venue relies on

> Not financial advice. Automated trading can lose money quickly. Paper
> results are an upper bound for maker strategies.
