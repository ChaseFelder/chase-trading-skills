---
name: strategy-lifecycle
description: Evidence-gated lifecycle for trading strategies. Pre-registered rules, promotion gates and kill conditions per stage (backtest, paper, micro-probe, live), frozen once data arrives; fill-conditioned scorecards with falsification p-values; a hash-chained append-only decision log; human approval before real money; and the house-money size ratchet. Use to decide whether a strategy advances, holds, scales or dies.
---

# Strategy Lifecycle

`prediction-market-live-ops` sets the doctrine: every strategy goes backtest →
paper → live micro-probe → ratchet, each stage with a kill condition **written
down before the data arrives**, and nobody moves a goalpost quietly. This skill
makes that doctrine mechanical, so the rules are enforced by code instead of by
memory.

> Cross-references: doctrine in `prediction-market-live-ops`; edge, θ and
> sizing in `prediction-market-strategy`; loss limits in `risk-management` and
> the live-ops `safety_rails.py`. Strategies it judges: `kalshi-longshot-fade`
> (replay and paper results), `kalshi-bracket-pricer` (calibration, then
> paper). Paper results come from `kalshi-execution-stack`.

---

## The rules this code enforces

1. **Declare first.** A strategy is a JSON declaration: hypothesis, rules,
   the gates that promote it from this stage, and the conditions that kill it.
   Unknown gate names are refused, so a typo cannot silently disable a gate.
2. **Frozen once data arrives.** After any result is recorded under the
   current declaration, changing rules, gates or kill conditions is refused
   unless you re-declare with a written reason. The change and its diff go in
   the log, and the evaluation window restarts: results recorded under the old
   rules never count toward the new ones. (Windows follow when a result was
   *recorded*, not the trade time, so a backtest's old trades count for the
   declaration they were judged under.)
3. **Fill-conditioned results only.** A result is a filled, settled trade:
   stake, P&L after fees, won or lost, and the win probability its price
   implied. Quotes and unfilled orders are not results.
4. **Kill before promote.** Kill conditions are checked first. The core one is
   the pre-registered falsification test: given the edge you claimed (for
   example +3 points of win rate over the price), how likely is it to win this
   rarely? Below the declared threshold, the strategy is dead.
5. **Real money needs a person.** Entering `micro_probe` or `live` requires
   `approved_by`, and it is recorded. Stages cannot be skipped.
6. **Everything is logged.** Declarations, re-declarations, verdicts,
   promotions, kills and ratchet moves go to `decisions.jsonl`, each record
   carrying the hash of the one before it. `verify` detects any edit.
7. **Scale with house money.** The ratchet doubles size only when profit made
   at the current size covers the next step's extra risk, after enough
   results, with EV per dollar still at least half the reference; it steps
   back on trailing losses.

## Scorecard metrics

| Metric | Meaning | Typical gate |
|---|---|---|
| `trades`, `days`, `events` | sample size | ≥ 150 trades, ≥ 14 days (paper) |
| `ev_per_stake` | P&L per dollar at risk | ≥ 0 after fees |
| `p_value_no_edge` | P(at least this many wins if every price was fair) | ≤ 0.10 paper, ≤ 0.05 to scale |
| `p_value_claimed` | P(at most this many wins if the claimed edge were real) | kill below 0.02 |
| `top5_share` | share of profit from the 5 best events | ≤ 0.5 |
| `both_halves_positive` | chronological halves both made money | true |
| `max_drawdown` | worst peak-to-trough of cumulative P&L | kill above your limit |
| `fill_ratio` | live EV/stake ÷ paper EV/stake (with `--reference-ev`) | ≥ 0.5 (micro-probe) |

Independence matters: the p-values treat trades as independent. Brackets of
the same event are not (only one can win), and same-day weather in nearby
cities is correlated, so read the p-values as optimistic when many results
share an event.

---

## Prerequisites

- Python 3.9+, standard library only
- Results from `kalshi-longshot-fade` (replay JSON), a
  `kalshi-execution-stack` paper ledger, or any JSONL in the results format

---

## Quick Start

```bash
cd skills/strategy-lifecycle/scripts

python registry.py --demo        # declare, refuse a silent change, re-declare, verify the log
python gate_check.py --demo      # zero-edge book KILLED, real-edge book PROMOTED
python scorecard.py --demo
python ratchet.py --demo

# A real workflow (registry lives in ./lifecycle)
python registry.py declare fade_paper.json
python registry.py import-paper longshot-fade-wx ../../kalshi-longshot-fade/scripts/paper/fade/ledger.jsonl \
    --strategy-tag longshot-fade
python gate_check.py longshot-fade-wx --record
python gate_check.py longshot-fade-wx --record --apply-kill
python gate_check.py longshot-fade-wx --record --promote-to micro_probe --next fade_probe.json --approved-by Chase
python ratchet.py longshot-fade-wx --reference-ev 0.031 --apply
python registry.py verify

# Score a replay (an upper bound, never a promotion by itself)
python scorecard.py --from-replay ../../kalshi-longshot-fade/scripts/replay.json --claimed-edge 0.03
```

Example declaration (`fade_paper.json`):

```json
{"name": "longshot-fade-wx", "stage": "paper",
 "hypothesis": "Maker NO bids on $0.05-0.20 weather brackets win more often than price implies",
 "rules": {"band": [0.05, 0.20], "event_loss_cap_pct": 0.02, "pull_minutes": 30,
           "ratchet": {"steps": [1, 2, 4, 8], "unit_risk": 5, "min_trades": 30,
                       "continuity": 0.5, "trail_n": 20, "drop_below": 0.0}},
 "gates": {"min_trades": 150, "min_days": 14, "min_ev_per_stake": 0.0, "max_p_value": 0.10,
           "max_top5_share": 0.5, "both_halves_positive": true},
 "kill": {"claimed_edge": 0.03, "claimed_edge_p_below": 0.02, "max_loss": 50}}
```

---

## Files

### References
- `references/gates-and-statistics.md` — what each test means, how to pick thresholds, worked numbers, and the independence caveat

### Scripts
- `scripts/lifecycle.py` — core: `Registry`, `DecisionLog`, `scorecard`, `evaluate`
- `scripts/registry.py` — declare / re-declare, add or import results, end, verify the log
- `scripts/scorecard.py` — metrics for a registry window, a results file or a replay
- `scripts/gate_check.py` — KILL / PROMOTE / CONTINUE, record, apply, promote with approval
- `scripts/ratchet.py` — house-money size steps with drop-back
