---
name: kalshi-bracket-pricer
description: Model vs market for Kalshi range brackets. Prices every bracket of an event from spot and volatility (log-normal or variance-matched Student-t) or from a forecast level, with Kalshi's own strike rules so an event sums to 1; keyless vol inputs (Deribit DVOL, Coinbase realized, Cboe VIX/VXN); a fee-aware edge scan with the θ gate and a depth walk; and out-of-sample calibration against Kalshi results and the market mid. Use for KXBTC, KXETH, KXINX, KXNASDAQ100 or weather brackets.
---

# Kalshi Bracket Pricer

The second strategy `prediction-market-strategy` rates as working: buy YES
when a **calibrated** model says a bracket is materially underpriced, by more
than θ after fees. This skill is the model, its inputs, the edge scan, and
the calibration that decides whether the model deserves to be believed.

> Cross-references: contract semantics and the σ-from-vol idea in
> `kalshi-crypto-index-markets` and `kalshi-weather-markets`; θ, net edge and
> Kelly in `prediction-market-strategy`; settled data from `kalshi-history`;
> fees from `kalshi-execution-stack` (`kalshi_fees.py`); paper trading through
> `kalshi-execution-stack`; promotion gates in `strategy-lifecycle`.

---

## What it computes

For an event with settlement value X at close:

- **Prices** (BTC, ETH, S&P 500, Nasdaq-100): `ln X = ln S − s²/2 + s·Z`,
  `s = σ√T`; Z normal, or Student-t (ν = 5 default) scaled to unit variance so
  both shapes have the same variance.
- **Numbers** (temperatures): `X = μ + sd·Z` from your forecast.
- **Brackets** use each market's `strike_type` on the event's settlement grid
  (`between` = floor..cap inclusive, `greater` = above floor, `less` = below
  cap), so the YES regions tile the line and probabilities sum to 1.
- **Horizon**: calendar time for crypto, regular-session minutes for indexes.

Then for each bracket: net edge of taking YES or NO at the quoted ask after
the conservative taker fee, the maker bid θ below the model value, and a
`TAKE` flag only when the edge still clears θ after walking the real book to
your size. NO-side numbers are informational (see the reference).

## Settlement sources (Kalshi rules, checked 2026-12-21)

| Series | Settles on | Close |
|---|---|---|
| KXBTC / KXETH | simple average of the last 60 seconds of CF Benchmarks BRTI / ERTI | 5 pm EST daily (hourly events too) |
| KXINX | end-of-day S&P 500 value | 4 pm ET |
| KXNASDAQ100 | end-of-day Nasdaq-100 value | 4 pm ET |

The spot used for crypto is Coinbase, a proxy for the index. That and the
60-second average are why `edge_scan.py` refuses the last 30 minutes before a
close.

---

## Prerequisites

- Python 3.9+, standard library only
- Network for live use: `external-api.kalshi.com`, `api.exchange.coinbase.com`,
  `www.deribit.com`, `cdn.cboe.com` (all keyless)
- For KXINX / KXNASDAQ100 live scans you supply the index level (`--spot`):
  no free real-time index feed is used

---

## Quick Start

```bash
cd skills/kalshi-bracket-pricer/scripts

# Offline demos
python bracket_probs.py --demo
python vol_inputs.py --demo
python edge_scan.py --demo
python calibrate.py --demo

# Live, keyless, nothing is sent
python vol_inputs.py --asset BTC                        # spot, DVOL, realized vol
python edge_scan.py --series KXBTC                      # next event >= 30 min out
python edge_scan.py --series KXETH --vol-source realized --model t
python edge_scan.py --series KXINX --spot 7480          # vol from VIX
python edge_scan.py --event KXHIGHNY-26DEC22 --space level --mu 44 --sd 2.5

# Calibration on settled events (fetch with kalshi-history first)
python ../../kalshi-history/scripts/fetch_settled_markets.py --series KXBTC --start 2026-09-01 --event-hour 17
python ../../kalshi-history/scripts/fetch_candles.py --series KXBTC --start 2026-12-01 --period 60
python calibrate.py --series KXBTC --event-hour 17 --hours-before 6 --vol-source dvol
python ../../kalshi-history/scripts/fetch_settled_markets.py --series KXINX --start 2026-08-01
python calibrate.py --series KXINX
```

---

## First calibration on real data (fitted on Sep to Nov 2026, judged on Dec 1 to 19)

| Series | Decision | Vol | Fitted | Holdout log loss (fitted / plain normal) | Holdout Brier vs market mid |
|---|---|---|---|---|---|
| KXBTC 5 pm | 6h before close | DVOL | t, vol ×0.85 | 2.284 / 2.347 | model 0.0525 vs market 0.0473 (96 brackets, first 6 December events) |
| KXBTC 5 pm | 6h before close | realized 7d | t, vol ×0.85 | 2.349 / 2.435 | |
| KXETH 5 pm | 6h before close | DVOL | t, vol ×0.85 | 0.839 / 0.912 | |
| KXINX | previous close | VIX | t, vol ×0.80 | 2.984 / 2.878 | model 0.0762 vs market 0.0753 (137 brackets) |
| KXNASDAQ100 | previous close | VXN | t, vol ×0.95 | 2.895 / 2.825 | |

Read: for crypto the fitted shape (fatter tails, vol a little below DVOL)
helped out of sample. For the indexes the fit did **not** carry to December,
and on the brackets the market quoted, the market mid scored better than the
model for both KXBTC and KXINX. Nothing here shows an edge yet: one holdout month is 14 to 20
events. Run it again as months accumulate, and only paper-trade flags from a
series where the model beats the mid out of sample.

---

## Files

### References
- `references/model-and-calibration.md` — the model, its inputs and known gaps, calibration method, how to trade the output

### Scripts
- `scripts/bracket_probs.py` — distributions (stdlib normal and Student-t CDFs), horizons, bracket probabilities
- `scripts/vol_inputs.py` — Coinbase spot and realized vol, Deribit DVOL, Cboe VIX/VXN
- `scripts/edge_scan.py` — live model vs market table with fees, θ, maker limits and depth check
- `scripts/calibrate.py` — out-of-sample log loss, Brier, reliability and model vs market on settled events
