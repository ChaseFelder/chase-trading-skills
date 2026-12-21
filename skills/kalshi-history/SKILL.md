---
name: kalshi-history
description: Settlement-correct Kalshi research data, keyless. Settled markets with official results, candlesticks, the trade tape (recorded live or backfilled, in kalshi-stack firehose format) and event overround over time, in a local SQLite store with result and bracket-partition validation. Use before any Kalshi backtest, replay or calibration.
---

# Kalshi History

A local, settlement-correct research dataset for Kalshi. Everything here uses
Kalshi's **public** market-data endpoints, so no API key is needed.

Why it exists: the two durable Kalshi edges in `prediction-market-strategy`
(the maker longshot fade and model vs. market brackets) can only be tested
honestly against Kalshi's own results and the trades that really printed.
Re-deriving outcomes from a look-alike feed, or reading a bracket's bounds
wrong, has produced double- and quadruple-digit phantom backtests before.

> Cross-references: API mechanics in `kalshi-api`; contract semantics in
> `kalshi-weather-markets` and `kalshi-crypto-index-markets`; methodology in
> `prediction-market-strategy` and `prediction-market-live-ops`. Consumers of
> this data: `kalshi-longshot-fade`, `kalshi-bracket-pricer`,
> `kalshi-execution-stack` (paper fills), `strategy-lifecycle`.

---

## Start recording trades today

Maker strategies are judged by which resting orders real trades would have
filled. Kalshi keeps the trade tape, but recording it yourself gives you a
complete, replayable file that does not depend on later archive changes.
Start the recorder first, then do the rest of the research while it runs:

```bash
python scripts/record_trades.py poll --series KXHIGH KXINX KXNASDAQ100 KXBTC KXETH \
    --out data/firehose --db data/kalshi_history.sqlite
```

It follows `GET /markets/trades` (every market, newest prints first), keeps the
prefixes you list, dedupes by `trade_id`, resumes from where it stopped, and
writes daily gzip CSVs in the **kalshi-stack firehose format**
(`ts_ms,ticker,yes_price_decicents,count_fp,taker_side`), so kalshi-stack's
`backtest/` toolkit reads them unchanged. The whole exchange printed about
300 trades a second when this was written; one sweep of a few seconds of
tape is a handful of requests.

---

## Prerequisites

- Python 3.9+, standard library only (`sqlite3`, `urllib`, `gzip`)
- Network access to `external-api.kalshi.com`
- No API key. Public requests are rate limited (about 600 tokens, list calls
  cost 50 to 100, so a few requests a second); the client paces itself from
  Kalshi's `X-RateLimit-*` headers and backs off on 429

---

## Quick Start

```bash
cd skills/kalshi-history/scripts

# 1. Settled markets with official results (live + historical tiers), validated
python fetch_settled_markets.py --series KXHIGHNY KXINX --start 2026-11-01 --end 2026-12-20
# hourly crypto series are huge: take only the 5 pm daily event
python fetch_settled_markets.py --series KXBTC KXETH --start 2026-10-01 --event-hour 17

# 2. Hourly candles for those markets
python fetch_candles.py --series KXHIGHNY KXINX --start 2026-11-01 --period 60

# 3. Trades for the same markets (backfill), and the live recorder
python record_trades.py backfill --series KXHIGHNY        # uses $KALSHI_HISTORY_DB or the default store
python record_trades.py poll --series KXHIGH --out data/firehose

# 4. Overround per event over time, or for open events right now
python event_overround.py --series KXHIGHNY --step 60 --csv overround.csv
python event_overround.py --live KXHIGHNY KXINX

python kalshi_store.py summary          # what is in the store
```

Every script has `--demo`, which runs offline on canned data.

The store is SQLite in WAL mode with short write transactions, so the recorder
can keep writing while fetchers and replays run against the same file.

---

## What gets stored

SQLite at `data/kalshi_history.sqlite` (override with `--db` or
`KALSHI_HISTORY_DB`). Prices in dollars, counts in contracts, times in UTC
epoch seconds.

| Table | Key | Contents |
|---|---|---|
| `series` | series_ticker | `fee_type`, `fee_multiplier`, frequency, settlement sources |
| `markets` | ticker | event, `strike_type`, `floor_strike`, `cap_strike`, open/close times, **`result`**, **`expiration_value`**, our `result_check` |
| `candles` | ticker, period, end_ts | OHLC of best YES bid, YES ask and traded price; volume; open interest |
| `trades` | trade_id | ticker, time, YES price, count, `taker_side` |

### Reading the contract correctly

Settlement is **Kalshi's `result` field**, full stop. The store keeps it and
everything downstream settles on it. Separately, every market is
cross-checked: its `expiration_value` under its `strike_type` must reproduce
`result`. Verified live on 2026-12-21 against KXHIGHNY, KXINX and KXBTC:

| strike_type | YES when | Example |
|---|---|---|
| `between` | floor ≤ value ≤ cap (**both ends inclusive**) | KXHIGHNY B40.5: floor 40, cap 41; a 41°F high settled YES |
| `greater` | value > floor | T47: "48° or above" |
| `less` | value < cap | T40: "39° or below" |
| `greater_or_equal` / `less_or_equal` | ≥ floor / ≤ cap | |

A mismatch means our reading of the contract is wrong, not Kalshi; the
script exits non-zero. The `--demo` shows the classic bug: reading B40.5 as
half-open [40, 41) flips its 41°F YES to NO, the off-by-one behind the
plugin's documented +1640% phantom backtest.

Range events must also be **partitions**: their brackets, placed on the
settlement grid (1° for weather, 0.01 for BTC, 0.0001-wide gaps for S&P caps
like 7524.9999), tile the number line with exactly one YES. "Above X"
ladders (KXBTCD-style) are nested, not exclusive, and are excluded from
overround sums and from mutually-exclusive worst-case math.

### Live and historical tiers

Kalshi moves old data out of the live endpoints. `GET /historical/cutoff`
gives the boundary per data type (it was 2026-10-27 for markets and trades
on 2026-12-21). Settled markets, their candles and their trades before the
cutoff exist **only** under `/historical/markets`, `/historical/markets/{t}/candlesticks`
and `/historical/trades`. The scripts route automatically and fall back to the
other tier on a 404. Archived candles use `open`/`close` keys instead of
`open_dollars`/`close_dollars`; both are parsed.

### No look-ahead

A candle's `end_ts` is the inclusive end of its period. A decision at time T
may use only candles with `end_ts ≤ T`. `event_overround.py` uses this as-of
join; do the same in any replay (see `prediction-market-live-ops`).

---

## Overround

For a partition event, fair YES prices sum to $1.00. `event_overround.py`
reports three sums per instant, plus where the excess sits:

- `sum_ask`: cost to buy YES on every bracket (the taker's price of the set)
- `sum_bid`: proceeds from selling YES on every bracket
- `sum_mid`: the usual overround figure
- `longshot_mid`: midpoint mass in brackets priced ≤ $0.20 (where the
  favorite-longshot bias puts the overpricing)

Empty sides are common in the cheap tails (no YES bid at all); they are
counted in `n_no_bid` / `n_no_ask`. Read `sum_mid` with those counts.

---

## Validation done for this skill

- Result cross-check: about 19,500 settled markets all reproduced Kalshi's
  result and every event was a partition with exactly one YES: KXHIGHNY
  Sep 1 to Dec 19 2026 (666 markets, 111 events), KXINX and KXNASDAQ100
  Aug 1 to Dec 19 (5,880 markets, 196 events), and the 5 pm KXBTC and KXETH
  events Sep 1 to Dec 19 (13,000 markets, 222 events).
- Full pipeline exercised end to end on KXHIGHNY: 660 markets of hourly
  candles and 939,538 backfilled trades, then replayed by
  `kalshi-longshot-fade`.
- Historical-tier routing exercised on September 2026 markets (markets,
  candles and trades all served from `/historical/*`).
- Firehose output read back with kalshi-stack's own `backtest.firehose`
  parser.
- Unit tests: `tests/test_kalshi_history.py` (settlement predicates, grid
  partitions including the inclusive-bracket bug, orderbook and trade parsing,
  pagination and rate-limit pacing, store upserts, overround sums).
- Still to do by hand (spec item): compare 20 events against kalshi.com.
  `python scripts/kalshi_public.py market <ticker>` prints the fields to
  compare.

---

## Files

### Scripts
- `scripts/kalshi_public.py` — keyless client (pacing, pagination, live/historical routing), fixed-point parsing, order-book normalization, `yes_wins` / `settle_interval` / `event_partition` / `check_result`
- `scripts/kalshi_store.py` — SQLite schema and upserts
- `scripts/fetch_settled_markets.py` — settled markets for series and dates, both tiers, validated
- `scripts/fetch_candles.py` — candles for stored markets, chunked to Kalshi's 5,000-period limit
- `scripts/record_trades.py` — live trade recorder (poll) and per-market backfill; firehose CSV and/or SQLite
- `scripts/event_overround.py` — overround per event over time (as-of joins) or live

### References
- `references/data-model.md` — endpoints used, field mapping, rate limits, tiers, firehose format and fill semantics, known gaps

> Not financial advice. Data quality is your responsibility: verify a sample
> of events by hand before trusting any result built on this store.
