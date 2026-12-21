# Kalshi V2 Order Lifecycle (what `kalshi_live.py` relies on)

Source: docs.kalshi.com, read 2026-12-21 (Create Order V2, Cancel Order V2,
Get Order, Order Errors, Exchange Sharding, Rate Limits, Fee Rounding).

## Create — `POST /trade-api/v2/portfolio/events/orders`

```json
{
  "ticker": "KXHIGHNY-26DEC22-B44.5",
  "client_order_id": "fade-3f9a1c",
  "side": "ask",
  "count": "5.00",
  "price": "0.1000",
  "time_in_force": "good_till_canceled",
  "self_trade_prevention_type": "taker_at_cross",
  "post_only": true,
  "cancel_order_on_pause": true,
  "subaccount": 0
}
```

That body is **BUY NO 5 @ $0.90**: V2 quotes everything on the YES book, so
buying NO at q is an `ask` (sell YES) at 1 − q.

| Field | Rule |
|---|---|
| `side` | `bid` (buy YES) or `ask` (sell YES = buy NO) |
| `price` | YES price, fixed-point dollars string; on the market's `price_ranges` step |
| `count` | contracts, fixed-point string (0.01 granularity; whole on whole-contract markets) |
| `time_in_force` | required: `good_till_canceled`, `immediate_or_cancel`, `fill_or_kill` |
| `self_trade_prevention_type` | required: `taker_at_cross` or `maker` |
| `post_only` | only with GTC; a crossing post-only create returns 400 |
| `client_order_id` | ≤ 64 chars of letters, digits, `_ - : + = /`; unique per subaccount and shard while open |
| `exchange_index` | omit to auto-route by ticker; a wrong explicit shard returns 404 `market_not_found` |
| `expiration_time` | optional Unix seconds, with GTC only |

Response 201: `order_id`, `client_order_id`, `fill_count`, `remaining_count`,
`average_fill_price` and `average_fee_paid` when something filled, `ts_ms`.
**201 means accepted, not resting.** `409 order_in_progress` /
`order_already_exists` leave the outcome unknown: look the order up, do not
resubmit.

The legacy `/portfolio/orders` create/cancel/amend/decrease/batch writes
return `410 Gone` (`deprecated_v1_order_endpoint`).

## Cancel — `DELETE /trade-api/v2/portfolio/events/orders/{order_id}?market_ticker=...`

Response 200: `{order_id, client_order_id, reduced_by, ts_ms}`. Costs 2 tokens.

A cancel with no `market_ticker` and no `exchange_index` goes to shard 0. If
the order rests on another shard (crypto is on 2): **404 `not_found` while the
order is still resting.** Always send `market_ticker`.

Truthful outcome after a 404: read `GET /portfolio/orders/{order_id}`
(reads lag writes; wait briefly):

| Order status | Outcome |
|---|---|
| `executed` | already_gone (filled) — treat as a fill race, not a cancel |
| `canceled` | already_gone (cancelled) |
| `resting` | failed — the cancel never reached it |
| unreadable | failed — assume it may be live |

The campaign behind `prediction-market-live-ops` lost $84 in one evening to
swallowed 404 cancels plus a re-anchoring loop stacking live orders.

## Cancel all — `DELETE /trade-api/v2/portfolio/events/orders`

Cancels across every shard, repeating passes; a 204 does not prove nothing
rests. `kalshi_live.py` instead lists resting orders and cancels each one with
a routed, verified cancel, so every failure is visible.

## Reads

`GET /portfolio/orders?status=resting|canceled|executed`, `GET
/portfolio/orders/{id}`. Fields used: `status`, `outcome_side`,
`yes_price_dollars`, `fill_count_fp`, `remaining_count_fp`,
`taker_fees_dollars`, `maker_fees_dollars`, `exchange_index`.
Completed orders older than `orders_updated_ts` (GET /historical/cutoff)
move to `/historical/orders`.

## Rate limits

Token buckets per tier; most requests cost 10 tokens, cancels 2.
`GET /account/limits` returns the tier and bucket sizes;
`GET /account/endpoint_costs` lists non-default costs. 429 carries no
`Retry-After`; back off. Single-order writes with an explicit
`exchange_index >= 1` bill that shard's write bucket; auto-routed writes bill
every shard's bucket.
