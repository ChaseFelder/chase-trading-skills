# Bracket model and calibration

## The model

Settlement value X at time T.

**Prices (log space).** `ln X = ln S + m + s·Z` with `s = σ·√T` and
`m = −s²/2`, so the normal version is a martingale (E[X] = S, no drift view).
For the Student-t version Z is a t with ν degrees of freedom scaled to unit
variance, `Z = t_ν · √((ν − 2)/ν)`, so normal and t share the same variance
and differ only in shape: the t puts more mass at the centre and in the far
tails and less on the shoulders. ν = 5 is the default
(`kalshi-crypto-index-markets` recommends a t with ν ≈ 5 for tail inflation).

**Numbers (level space).** `X = μ + sd·Z` for things forecast as a number,
such as a daily high temperature. μ and sd come from your forecast
(`kalshi-weather-markets` covers forecast sources and their errors).

**Brackets.** `P(bracket) = F(hi) − F(lo)` over the bracket's YES region from
`kalshi_public.settle_interval`: `between` is floor..cap inclusive, `greater`
is strictly above floor, `less` strictly below cap, on the event's settlement
grid (whole degrees for weather, cents for BTC). The regions tile the line, so
an event's probabilities sum to 1. "Above X" ladders are nested, not a
partition, and are refused.

## Inputs

| Series | Settles on (Kalshi rules, checked 2026-12-21) | Spot used | Vol used |
|---|---|---|---|
| KXBTC | simple average of the 60 seconds of CF Benchmarks BRTI before 5 pm EST (daily) or the hour (hourly) | Coinbase BTC-USD (proxy) | Deribit DVOL BTC, or Coinbase realized |
| KXETH | same with the ETH index (ERTI) | Coinbase ETH-USD (proxy) | Deribit DVOL ETH, or realized |
| KXINX | end-of-day S&P 500 value | yours (`--spot`) | Cboe VIX close |
| KXNASDAQ100 | end-of-day Nasdaq-100 value | yours (`--spot`) | Cboe VXN close |

Horizon: crypto in calendar time (`T = seconds / (365 × 86400)`, matching how
DVOL and crypto realized vol are annualized); indexes in trading time
(remaining regular-session minutes / (252 × 390)), the usual way of putting
VIX's variance on trading days. Holidays are not removed.

Known gaps, each one a reason the model can be wrong near the close:

- The 60-second settlement average has slightly less variance than a point
  price; ignored.
- Coinbase is not BRTI; the basis is usually a few dollars, which matters only
  when spot sits on a bracket edge.
- VIX is a 30-day implied vol, not today's; DVOL likewise. The calibration's
  fitted vol multiplier absorbs the average gap, not the day-to-day one.
- No drift, no jump model, no intraday vol pattern (the open and the close
  move more than lunch).

`edge_scan.py` refuses events closing within 30 minutes. In testing, a run one
minute before an hourly BTC close "found" 24-point edges: the market already
knew most of the settlement average, the model did not.

## Calibration (`calibrate.py`)

Out of sample by month: the vol multiplier k (0.5 to 2.0) and the shape
(normal or t) are fitted on earlier months by log loss, then judged on the
held-out months. Metrics:

- **log loss** per event, `−ln p(winning bracket)`: the proper score for
  a multi-outcome forecast; lower is better
- **Brier** per bracket, `(p − outcome)²`
- **reliability**: brackets grouped by predicted probability, with the
  observed YES rate in each group
- **vs market**: model Brier against the market mid's Brier on the same
  brackets at the same moment. This is the test that matters: a calibrated
  model that does not beat the market mid has no edge to trade.

No look-ahead: spot is the last hourly close at or before T (Coinbase candle
timestamps are candle starts, so the candle starting at T − 1h is used), vol
is computed from data before T, the index spot is the previous session's
settled value, and market mids come from the last candle ending at or before
the quote time.

## Trading the output

`net_edge = p − ask − fee` (`prediction-market-strategy`), with the fee
rounded up to the cent for the contract count, and the ask walked through the
real book to that count. Trade only when net edge clears θ (15 points under a
$2,000 bankroll, 20 at or above). Resting bids go θ below the model value.
The fade-style NO columns are informational: the plugin's evidence supports
the model-driven YES entry and the separate behavioral longshot fade
(`kalshi-longshot-fade`), not a model-driven fade.
