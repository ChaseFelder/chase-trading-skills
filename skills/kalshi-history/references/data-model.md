# Kalshi History — Data Model and Endpoint Notes

Verified against https://docs.kalshi.com and live responses on 2026-12-21.
Kalshi changes its API often (host, order schema, fixed-point fields,
historical split); when something breaks, start at
https://docs.kalshi.com/llms.txt and the changelog.

---

## Hosts

| Use | URL |
|---|---|
| REST (recommended) | `https://external-api.kalshi.com/trade-api/v2` |
| REST (still supported) | `https://api.elections.kalshi.com/trade-api/v2` |

All endpoints below are public GETs: no signing, no key.

---

## Endpoints used

| Endpoint | Used by | Notes |
|---|---|---|
| `GET /historical/cutoff` | all | `market_settled_ts`, `trades_created_ts`, `orders_updated_ts`, `market_positions_last_updated_ts` |
| `GET /series/{s}` | fetch_settled_markets | `fee_type`, `fee_multiplier`, `settlement_sources`, `exchange_index` |
| `GET /markets?series_ticker=&status=settled&min_settled_ts=&max_settled_ts=` | fetch_settled_markets | live tier, cursor paged, `limit` ≤ 1000 |
| `GET /historical/markets?series_ticker=` | fetch_settled_markets | archived tier, newest first, no date filters |
| `GET /markets/{t}`, `GET /historical/markets/{t}` | kalshi_public | single market |
| `GET /series/{s}/markets/{t}/candlesticks` | fetch_candles | `start_ts`, `end_ts` (seconds), `period_interval` 1/60/1440, ≤ 5,000 periods |
| `GET /historical/markets/{t}/candlesticks` | fetch_candles | same params; keys `open`/`close`, `volume`, `open_interest` |
| `GET /markets/trades` | record_trades | `min_ts`/`max_ts` in **seconds** (ms is a 400), `ticker`, `limit` ≤ 1000 |
| `GET /historical/trades` | record_trades backfill | same params |
| `GET /markets?series_ticker=&status=open` | event_overround --live | `yes_bid_dollars`, `yes_ask_dollars` per market |
| `GET /markets/{t}/orderbook` | kalshi_public, execution stack | `orderbook_fp.yes_dollars` / `no_dollars`, ascending, best bid LAST |

### Status values

The `status` **filter** and the `status` **field** use different words:

| Filter | Matches field |
|---|---|
| `unopened` | `initialized` (before open) |
| `open` | `active` |
| `paused` | `inactive` |
| `closed` | past close, not `finalized` |
| `settled` | `finalized` |

`result` is `yes`, `no`, `scalar` or empty. Only `yes`/`no` are binary
settlements; everything else is skipped by the backtest tools.

### Market fields stored

| Field | Meaning |
|---|---|
| `strike_type` | `between`, `greater`, `greater_or_equal`, `less`, `less_or_equal` (also `functional`, `custom`, `structured`, not modelled) |
| `floor_strike`, `cap_strike` | bracket bounds; see the YES rules in SKILL.md |
| `expiration_value` | the settled number (e.g. `"41.00"` °F, an index level) |
| `result` | official outcome; the only settlement truth |
| `close_time` | last trading time |
| `expected_expiration_time` | when settlement is expected (weather: next morning) |
| `exchange_index` | the matching-engine shard (crypto on 2, most others 0 on 2026-12-21) |

---

## Rate limits (public)

Unauthenticated requests have their own bucket. Observed on 2026-12-21:
`X-RateLimit-Limit: 600`, `/markets` list cost 100, `/markets/trades` cost 50,
refill roughly 200 tokens a second. 429 bodies are
`{"error":{"code":"too_many_requests"}}` with no `Retry-After`.
`PublicClient` waits when `Remaining < Cost` for the time the bucket needs to
refill, and backs off exponentially on 429 and 5xx.

Pagination: stop on an empty cursor. A cursor Kalshi cannot decode silently
returns page one, so the client also stops if a cursor repeats.

---

## Firehose CSV format (kalshi-stack compatible)

```
ts_ms,ticker,yes_price_decicents,count_fp,taker_side
1797822954741,KXHIGHNY-26DEC21-B44.5,70,334.00,yes
```

- `yes_price_decicents`: YES price in tenths of a cent (7.0¢ → 70)
- `taker_side`: the outcome the taker is long after the trade (Kalshi's
  `taker_outcome_side`; the older `taker_side` field means the same)

**Which resting orders a print fills.** A taker who buys YES (or sells NO)
lifts resting NO bids, best first. So:

- a resting **NO bid at q** fills on prints with `taker_side = yes` and
  YES price ≥ 1 − q (i.e. NO price ≤ q)
- a resting **YES bid at p** fills on prints with `taker_side = no` and
  YES price ≤ p

A print strictly through your price means you would have been filled before
it. A print AT your price fills you only after the contracts queued ahead of
you at that price (`kalshi-execution-stack` models this queue).

---

## Known gaps

- `fetch_settled_markets.py` reads whole series; hourly series are large.
- The recorder polls; if it is down, backfill the gap with
  `record_trades.py backfill` (trades are kept by Kalshi, live then
  historical).
- Weather events change bracket sets over the year; never assume widths.
- Scalar and multivariate (combo) markets are out of scope.
