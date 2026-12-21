# Gates and statistics

## The two binary tests

Each filled binary trade has a price q, the win probability the market
charged you for. Over n trades with prices q_1..q_n the number of wins W is a
sum of independent Bernoullis (a Poisson-binomial), computed exactly here.

**Is there any edge?** `p_value_no_edge = P(W >= w_obs | win prob = q_i)`.
If prices were fair, how often would you win at least this often? Small values
are evidence the strategy beats its prices.

**Is the claimed edge falsified?** `p_value_claimed = P(W <= w_obs | win prob =
q_i + e)`, where e is the edge you declared before the data. If the edge were
real, how often would you win this rarely? This is the kill test from
`prediction-market-live-ops` (the tennis dust book that replayed +125% went
0 for 78 live, P < 2%).

Worked numbers (synthetic, 400 NO fills at $0.88, `gate_check.py --demo`):

| Book | true win rate | wins | expected at price | p(no edge) | P(≤ wins \| +3 pts) | verdict |
|---|---|---|---|---|---|---|
| zero edge | 0.88 | 347 | 352 | 0.80 | 0.003 | KILL |
| real edge | 0.93 | 371 | 352 | 0.001 | 0.91 | PROMOTE |

With a small sample neither test is decisive. That is the point of `min_trades`:
at 40 trades a 5-point edge on $0.88 contracts is not distinguishable from
none, and the verdict is CONTINUE.

## Picking thresholds

- **min_trades** from power: to tell a win rate of q + e from q with about 80%
  power at the 5% level needs roughly n ≈ 6.2 × q(1 − q) / e². For q = 0.88,
  e = 0.03 that is about 730 fills; for e = 0.05, about 260. Paper can get
  there; a micro-probe usually cannot, so the probe's gates should be about
  fill quality (`fill_ratio`) and the kill test, not proof of edge.
- **claimed_edge** is what you would need for the strategy to be worth
  running, not what the backtest showed (backtests of passive fills are upper
  bounds).
- **max_top5_share** guards against lottery books: if five events made most of
  the money, there is no pattern yet.
- **both_halves_positive** is the cheapest regime check. A strategy that only
  worked in one half is a regime bet.

## Independence caveat

The binomial tests assume independent trades. They are not when:

- several brackets of the same event are held (only one can resolve YES, so
  losses are negatively correlated and wins come in groups),
- events share a driver (same-day weather in nearby cities, BTC and ETH),
- the same position is counted in a mirror market.

Count positions per event when in doubt, or cluster by event and use the event
as the unit. Either way the p-values here are optimistic under positive
correlation.

## Re-declaration

A re-declaration is not a failure, it is the honest path when a threshold was
miscalibrated. It writes the old and new values, your reason and a new
version, and restarts the evaluation window. What it prevents is moving a
gate after seeing which side of it the data fell.
