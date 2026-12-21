# Longshot fade: evidence, rules and fill model

## Evidence (summarized from `prediction-market-strategy`)

- Whelan, *Makers and Takers: The Economics of the Kalshi Prediction Market*:
  over 300k Kalshi contracts the average pre-fee return is about −20%,
  concentrated in takers and in longshot buyers; makers earn positive returns.
- Favorite-longshot bias (Thaler and Ziemba, and the betting-market literature
  since): longshots win less often than their price implies.
- A fee-inclusive rotating-CV backtest on Kalshi weather markets reported in
  `prediction-market-strategy`: about +1.7 to 3.3% taker ROI and +7.9 to 9%
  maker ROI on the fade.
- The same skill's warning: re-deriving outcomes instead of using Kalshi's
  `result` flipped about 10% of outcomes and produced a fake +18% fade edge.
  Everything here settles on `result`.

The edge is small per dollar and paid for with rare large losses: a NO bid at
$0.88 risks $0.88 to make $0.12. It only survives with many independent
events and a hard cap per event.

## Why each rule

- **Partitions only.** In a range event exactly one bracket wins, so NO bids
  on several in-band brackets lose on at most one of them. In an "above X"
  ladder the thresholds are nested: one move can hit them all.
- **Post-only.** Taking pays the spread plus the taker fee
  (`0.07 × C × P × (1−P)`, rounded up), which is larger than the edge. On the
  series checked on 2026-12-21 (KXHIGHNY, KXINX, KXNASDAQ100, KXBTC, KXETH)
  the fee type was `quadratic`, so makers pay no fee; `kalshi_fees.py` reads
  each series' `fee_type` rather than assuming it.
- **Join, improve only on wide spreads.** Improving by a cent on a one-cent
  spread would cross. Improving on a 3c spread puts us alone at the top and
  still resting.
- **Event cap via worst case, counting resting orders as filled.** A fill
  burst during a fast move can fill every rung at once; the cap must hold then.
- **Pull 30 minutes before close.** Near the close the flow knows the answer
  (weather observations, the index level). A longshot NO bid that fills then
  is usually the wrong side.
- **Kelly only from measured rates.** Kelly on a guessed hit rate is a
  leverage dial with no basis.

## Fill model (paper exchange and replay)

A resting NO bid at q is the same order as a YES ask at 1 − q on Kalshi's
single YES book. It fills when a taker **buys YES** (`taker_outcome_side =
yes`) at a YES price ≥ 1 − q:

- strictly through our price: we fill (we had priority over worse prices);
- exactly at our price: the queue ahead of us fills first.

The replay does not know the queue at decision time (`--queue-ahead`), and it
cannot know whether our order would have changed what traders did. Both make
replay P&L an **upper bound**. Real fills skew toward the prints that move
against us (adverse selection); compare the YES rate on filled versus unfilled
candidates in the report, and judge the live probe on filled orders only.

## Failure modes to watch

| Failure | Sign | Response |
|---|---|---|
| Phantom edge from wrong settlement | P&L disagrees with Kalshi results | settle on `result` only (done) |
| Concentration | top-5 share of profit near 100% | more events, more series; edge not shown |
| Regime change | holdout half negative | stop; re-declare before testing again |
| Adverse selection | YES rate on filled ≫ unfilled | widen the pull window, smaller rungs |
| Thin tails | many events skipped "no YES bid" | normal; a tail with no bid has no one to fade |
| Correlated events | same-day weather in nearby cities | the per-event cap does not cover it; keep the daily loss limit in the rails |
