---
name: kalshi-longshot-fade
description: The Kalshi favorite-longshot fade as working code. Scans range events for brackets with YES mid in the $0.05-$0.20 band, prices post-only NO bids, caps each event's worst case, runs on the paper exchange from the live tape, and replays history with holdout, concentration and fill-conditioned hit-rate guards. Use to research, replay or paper-trade the maker longshot fade.
---

# Kalshi Longshot Fade

The one Kalshi strategy the plugin rates as durable (`prediction-market-strategy`):
cheap longshot brackets are overpriced, so **rest maker NO bids on brackets priced
about $0.05 to $0.20, across many events, and survive the rare hit with a
per-event loss cap.** It is a behavioral edge, not a forecast.

This skill turns that rule into code that a scheduler can run on paper, and into
a replay that is honest about what it cannot know.

> Cross-references: the evidence and the failure modes are in
> `prediction-market-strategy`; the validation ladder (replay, then paper, then
> a live micro-probe) and the safety rails are in `prediction-market-live-ops`;
> per-event worst case in `risk-management` (`cross_market_exposure.py`); data
> from `kalshi-history`; orders go through `kalshi-execution-stack`; the
> promotion gates live in `strategy-lifecycle`. Contract rules per series:
> `kalshi-weather-markets`, `kalshi-crypto-index-markets`.

---

## The rules (pre-registered)

| Rule | Default | Why |
|---|---|---|
| Events | range partitions only (exactly one bracket resolves YES) | NO bids on nested "above X" ladders are one bet, not many |
| Band | YES mid in [$0.05, $0.20], YES bid present | where the literature finds the overpricing |
| Order | post-only NO bid, join the best NO bid; improve 1c only if spread ≥ 3c | a fade that takes pays the spread and the taker fee |
| Size | `max_order_notional` per rung, scaled down together until the event worst case ≤ `event_loss_cap` | one hit must never sink the book |
| Event cap | 2% of budget by default (`--event-risk-pct`) | `risk-management` per-trade limit |
| Kelly | quarter-Kelly cap only with a **measured** YES hit rate | never from a guess |
| Timing | new bids from 48h to 1h before close; pull everything 30 min before close | late flow is informed (weather obs, index prints) |
| Requote | cancel and re-place when the wanted price moves; cancel when a bracket leaves the band | no amend; one change at a time |

Worst case for an event = the loss if the held bracket with the biggest loss
resolves YES while every other NO wins (`kalshi_event_worst_case`, mutually
exclusive brackets, `covers_all_outcomes=False` because the ladder never holds
every bracket). Resting orders count as if filled.

**Falsification line**, fixed before data: on filled brackets, if observed YES
hits are at or above the hits implied by our NO prices, there is no fade edge
in that series, whatever the P&L says.

---

## Prerequisites

- Python 3.9+, standard library only
- `kalshi-history` (public client and store), `kalshi-execution-stack`
  (paper exchange, executor, rails), `risk-management` and
  `prediction-market-live-ops` scripts, all in this plugin
- No API key: scanning, replay and paper trading use public data only

---

## Quick Start

```bash
cd skills/kalshi-longshot-fade/scripts

# Offline demos
python scan_events.py --demo
python build_ladder.py --demo
python fade_strategy.py --demo
python replay_fade.py --demo

# What would the fade bid on right now? (live, keyless, nothing is sent)
python scan_events.py --series KXHIGHNY KXHIGHCHI KXINX --json > scan.json
python build_ladder.py --scan scan.json --budget 1000 --event-risk-pct 0.02

# Replay on recorded history (fetch with kalshi-history first)
python ../../kalshi-history/scripts/fetch_settled_markets.py --series KXHIGHNY --start 2026-09-01
python ../../kalshi-history/scripts/fetch_candles.py --series KXHIGHNY --start 2026-09-01 --period 60
python ../../kalshi-history/scripts/record_trades.py backfill --series KXHIGHNY
python replay_fade.py --series KXHIGHNY --hours-before 12 --queue-ahead 0
python replay_fade.py --series KXHIGHNY --hours-before 12 --queue-ahead 200

# Paper trading from the live tape (one cycle, or every 60 s)
python fade_strategy.py run --series KXHIGHNY KXINX --budget 1000 --dir paper/fade --once
python fade_strategy.py run --series KXHIGHNY KXHIGHCHI KXINX --budget 1000 --dir paper/fade --interval 60
```

`run` writes `state.json` and `ledger.jsonl` (paper exchange) and
`decisions.jsonl` (every place, cancel and skip with its reason) in `--dir`.

---

## What the replay can and cannot tell you

`replay_fade.py` makes the decision at `close - hours_before` from the **as-of
candle** (the last hourly candle ending at or before that time), sizes with the
same ladder code, then feeds every recorded print up to the pull time through
the same `PaperExchange` the paper bot uses, and settles on Kalshi's `result`.

- **Upper bound.** A print at or through our price fills us. The order book
  depth at decision time is not stored, so the queue ahead of our bid is an
  assumption (`--queue-ahead`; 0 is the front of the queue). Real fills are
  fewer and more adverse: the prints that reach a longshot NO bid are often
  the informed ones.
- **One quote per event.** It does not requote during the window, so it
  under-trades compared with the live strategy.
- **Guards, all reported:** chronological holdout (first 70% of days vs the
  last 30%; both halves must be positive), per-day P&L, share of profit from
  the top 1% and top 5 events, implied vs observed YES hits with the
  probability of seeing that few hits if prices were fair, and YES rate on
  filled vs unfilled candidates (adverse selection).

### First run on real data (KXHIGHNY, Sep 1 to Dec 19 2026, 111 events)

Decision 12h before close, $1,000 budget, 2% event cap, $20 per rung:

| | queue 0 | queue 200 |
|---|---|---|
| events traded | 62 | 61 |
| filled brackets | 71 | 70 |
| premium at risk | $1,385 | $1,364 |
| P&L (upper bound) | +$20.40 | +$17.80 |
| per premium dollar | +1.5% | +1.3% |
| holdout halves | +$11.21 / +$9.19 | +$6.95 / +$10.85 |
| top-5 share of profit | 21% | 21% |
| YES hits: implied / observed | 8.35 / 7 | 8.24 / 7 |
| P(≤ observed if fair) | 0.39 | 0.41 |

Read: positive and not concentrated, but **seven hits against 8.35 implied is
what fair prices produce four times in ten**. This sample does not show a fade
edge in NYC weather; it does not rule one out either. It needs many more
events and series (and the paper run) before anyone should believe it. At 6h
before close only 7 events had brackets left in the band.

---

## Path to live (from `prediction-market-live-ops`)

1. Replay: positive on both holdout halves, not driven by a few events, and
   observed hits below implied. Treated as an upper bound.
2. Paper (`fade_strategy.py run`) for 2 to 4 weeks across several series.
3. Live micro-probe with explicit human approval: smallest sizes, judged on
   **fill-conditioned** results only (hit rate and P&L on what actually filled).
4. `strategy-lifecycle` gates each step and ratchets size.

---

## Files

### References
- `references/evidence-and-rules.md` — the evidence for the bias, why each rule exists, fill model and its biases, known failure modes

### Scripts
- `scripts/scan_events.py` — live scan of range events: candidates in band, every skip with a reason
- `scripts/build_ladder.py` — NO-bid pricing and event-capped sizing (`OrderIntent`s)
- `scripts/fade_strategy.py` — `LongshotFade.plan()` plug-in plus the paper runner (`run`)
- `scripts/replay_fade.py` — historical replay with the guards
