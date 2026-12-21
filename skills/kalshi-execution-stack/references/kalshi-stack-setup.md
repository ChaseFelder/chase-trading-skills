# kalshi-stack: Setup and Fit

[kalshi-stack](https://github.com/agiprolabs/kalshi-stack) (MIT) is the
reference infrastructure from the plugin's authors: a Rust order client
(`crates/kalshi-client`), a WebSocket book mirror with a paper exchange and
trade recorder (`crates/market-mirror`), a stdlib Python replay toolkit
(`backtest/`) and a scheduler-driven drawdown breaker
(`ops/circuit_breaker.py`). Read at commit `01c9f76` on 2026-12-21.

---

## What this skill reuses, and what it does not

| kalshi-stack piece | Used here? | Why |
|---|---|---|
| Paper-fill semantics (maker fills only on prints that reach the level, queue, taker walk, official settlement) | **Yes**, re-implemented in `paper_exchange.py` | the rules are right; the Rust mirror cannot hold orders for hours |
| `backtest/` firehose format and guards (`evaluate.py`) | **Yes** | `kalshi-history` writes the same CSV; `kalshi-longshot-fade` and `strategy-lifecycle` apply the same guards |
| V2 order mapping, truthful cancel, shard routing | **Yes**, in `kalshi_live.py` | ported, plus the routed cancel the docs now recommend |
| `ops/circuit_breaker.py` | No | `prediction-market-live-ops/scripts/safety_rails.py` covers it (and more) |
| market-mirror daemon | Only for 15-minute crypto markets | see the limits below |

---

## Mirror limits (why daily markets use `paper_exchange.py`)

From the source (`crates/market-mirror/src`):

- `RESTING_ORDER_MAX_AGE_MS = 930_000`: resting paper orders older than
  15.5 minutes are purged. A daily ladder disappears after 15 minutes.
- `submit_order` refuses orders in the last 2 seconds of every :00/:15/:30/:45
  quarter hour, for every market.
- `ACTIVE_SERIES` is a hard-coded list of `*15M` series (KXBTC15M, KXETH15M,
  KXINX15M, ...). Daily weather and index range series are not tracked.
- `max_market_contracts()` hard-codes per-strategy caps; unknown strategies
  get 25 contracts per market.
- The WebSocket feed needs `KALSHI_KEY_ID` / `KALSHI_KEY_PATH`; without keys
  it falls back to REST polling, and the firehose recorder (WS-fed) does not
  run. `kalshi-history/scripts/record_trades.py` records the same format
  without keys.
- The HTTP API on 127.0.0.1:8087 is unauthenticated (settle and reset
  endpoints); it must stay loopback-only.

---

## Building and running it (15-minute crypto work)

Requires a Rust toolchain (`rustup`, stable).

```bash
git clone https://github.com/agiprolabs/kalshi-stack && cd kalshi-stack
cargo build --release                       # builds kalshi_client and mirror_daemon
cargo test -p market_mirror                 # includes fill_realism.rs

# Paper only: no keys needed (REST fallback). With keys, the WS feed and
# firehose recorder start too.
./target/release/mirror_daemon              # listens on 127.0.0.1:8087
```

Mirror HTTP API (all JSON, loopback):

| Method | Path | Body / notes |
|---|---|---|
| POST | `/api/shadow/order` | `{"strategy_id", "contract_ticker", "side": "yes"\|"no", "price_cents", "quantity", "is_taker"}` |
| POST | `/api/shadow/cancel` | `{"strategy_id", "market_ticker"?, "side"?, "min_price_cents"?, "max_price_cents"?}` |
| GET | `/api/shadow/orderbook/{ticker}` | mirrored book |
| GET | `/api/shadow/portfolio/{strategy_id}` | positions, cash, history |
| GET | `/api/shadow/metrics/{strategy_id}` | P&L, win rate, drawdown |
| GET | `/api/shadow/fills` | last 50 fills |
| POST | `/api/shadow/settle` | `{"ticker", "outcome_is_yes"}` (the daemon also auto-settles) |

Its fee model matches `kalshi_fees.py` with `precision=0.0001`
(`kalshi_taker_fee_usd`, validated by its authors on 2,000 real fills).

The live smoke test in kalshi-stack (`cargo run -p kalshi_client --example
place_and_cancel -- TICKER`) uses `KALSHI_EXCHANGE_INDEX` for shard routing
(default 2) and treats a cancel 404 as "already gone". The current Kalshi docs
say a 404 can also mean the wrong shard with the order still resting, which
is why `kalshi_live.py` routes cancels by `market_ticker` and reads the order
back before calling it gone.

---

## Replay toolkit

```bash
python -m backtest.examples.reproduce_dust_study data/firehose_*.csv.gz
```

`backtest/evaluate.py` holds the guards `kalshi-longshot-fade/scripts/replay_fade.py`
re-implements: chronological train/holdout split, per-day breakdown, top-share
concentration, and `expected_wins()` (expected wins and P(zero wins) for a
set of independent long-shot positions) for pre-registering a kill line.
