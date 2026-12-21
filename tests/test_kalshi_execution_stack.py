import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(ROOT / "kalshi-execution-stack" / "scripts"))

import kalshi_fees as kf  # noqa: E402
import paper_exchange as pe  # noqa: E402
import executor as exe  # noqa: E402
import kalshi_live as kl  # noqa: E402
import paper_feed as pf  # noqa: E402
from safety_rails import RailConfig, SafetyRails  # noqa: E402  (path added by executor)

TK = "KXHIGHNY-26DEC21-B44.5"


def book(yes=((0.08, 40.0),), no=((0.90, 25.0),)):
    return {"yes": list(yes), "no": list(no)}


class FeeTests(unittest.TestCase):
    def test_general_formula_and_rounding(self):
        self.assertEqual(kf.taker_fee(0.50, 100), 1.75)              # exact boundary stays 1.75
        self.assertEqual(kf.taker_fee(0.50, 1), 0.02)                # 0.0175 -> next cent
        self.assertEqual(kf.taker_fee(0.50, 1, precision=kf.DIRECT), 0.0175)
        self.assertEqual(kf.taker_fee(0.10, 1, precision=kf.DIRECT), 0.0063)
        self.assertAlmostEqual(kf.taker_fee(0.90, 10, precision=kf.DIRECT), 0.063)
        self.assertEqual(kf.taker_fee(0.5, 100, multiplier=0.5), 0.88)  # 0.875 -> 0.88

    def test_maker_fees_by_type(self):
        self.assertEqual(kf.maker_fee(0.5, 100, "quadratic"), 0.0)
        self.assertEqual(kf.maker_fee(0.5, 100, "quadratic_with_maker_fees"), 0.44)   # 0.4375 up
        self.assertEqual(kf.maker_fee(0.5, 100, "quadratic_with_combo_maker_fees"), 0.88)
        with self.assertRaises(ValueError):
            kf.taker_fee(0.5, 1, "flat")

    def test_fee_symmetric_in_price(self):
        for p in (0.05, 0.1, 0.2, 0.3):
            self.assertEqual(kf.taker_fee(p, 37, precision=kf.DIRECT),
                             kf.taker_fee(1 - p, 37, precision=kf.DIRECT))


class PaperExchangeTests(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.dir = Path(tempfile.mkdtemp())
        self.ex = pe.PaperExchange(state_file=str(self.dir / "s.json"),
                                   ledger_file=str(self.dir / "l.jsonl"),
                                   starting_cash=100.0, clock=lambda: self.t[0])
        self.ex.update_book(TK, book())

    def place(self, side="no", price=0.90, n=10, **kw):
        return self.ex.place(pe.OrderIntent(TK, side, price, n, strategy="s", **kw))

    def test_post_only_cross_rejected(self):
        # best YES bid 0.08 -> buying NO at 0.92 or more takes liquidity
        self.assertEqual(self.place(price=0.92)["status"], "rejected")
        self.assertEqual(self.place(price=0.91)["status"], "resting")

    def test_queue_then_fill_at_price(self):
        r = self.place()
        self.assertEqual(r["queue_ahead"], 25.0)
        self.assertEqual(self.ex.on_trade(TK, 0.10, 20, "yes", 1001), [])
        fills = self.ex.on_trade(TK, 0.10, 9, "yes", 1001)
        self.assertEqual(fills, [(r["order_id"], 4.0)])

    def test_print_through_price_fills_up_to_print_size(self):
        r = self.place()
        self.assertEqual(self.ex.on_trade(TK, 0.12, 3, "yes", 1001), [(r["order_id"], 3.0)])

    def test_wrong_taker_side_and_worse_price_do_not_fill(self):
        self.place()
        self.assertEqual(self.ex.on_trade(TK, 0.12, 50, "no", 1001), [])    # sellers of YES hit YES bids
        self.assertEqual(self.ex.on_trade(TK, 0.09, 50, "yes", 1001), [])   # NO at 0.91 is above our 0.90

    def test_print_before_order_ignored(self):
        self.place()
        self.assertEqual(self.ex.on_trade(TK, 0.12, 50, "yes", 999), [])

    def test_queue_capped_by_displayed_size(self):
        r = self.place()
        self.ex.update_book(TK, book(no=((0.90, 5.0),)))
        self.assertEqual(self.ex.orders[r["order_id"]].queue_ahead, 500)   # hundredths
        self.assertEqual(self.ex.on_trade(TK, 0.10, 7, "yes", 1001), [(r["order_id"], 2.0)])

    def test_best_price_fills_first_and_print_volume_shared(self):
        a = self.place(price=0.90, n=5)
        b = self.place(price=0.89, n=5)
        self.ex.update_book(TK, book(no=()))           # nobody displayed ahead of either
        fills = self.ex.on_trade(TK, 0.12, 7, "yes", 1001)    # NO 0.88: through both
        self.assertEqual(fills, [(a["order_id"], 5.0), (b["order_id"], 2.0)])

    def test_yes_bid_fills_on_no_taker(self):
        r = self.place(side="yes", price=0.07, n=4)
        self.assertEqual(self.ex.on_trade(TK, 0.06, 10, "no", 1001), [(r["order_id"], 4.0)])

    def test_taker_walk_and_ioc(self):
        self.ex.update_book(TK, book(yes=((0.08, 3.0), (0.07, 10.0))))
        r = self.place(price=0.93, n=5, post_only=False, time_in_force="immediate_or_cancel")
        # takes 3 @ NO 0.92 and 2 @ NO 0.93
        self.assertEqual((r["status"], r["filled"]), ("filled", 5.0))
        pos = self.ex.positions["s"][f"{TK}|no"]
        self.assertEqual(pos.cost, 3 * 9200 + 2 * 9300)
        fee = pe.px(kf.taker_fee(0.92, 3, precision=kf.DIRECT)) + pe.px(kf.taker_fee(0.93, 2, precision=kf.DIRECT))
        self.assertEqual(pos.fees, fee)

    def test_ioc_remainder_cancelled(self):
        self.ex.update_book(TK, book(yes=((0.08, 3.0),)))
        r = self.place(price=0.92, n=5, post_only=False, time_in_force="immediate_or_cancel")
        self.assertEqual((r["status"], r["filled"], r["remaining"]), ("cancelled", 3.0, 2.0))

    def test_settlement_pnl_both_ways(self):
        self.assertEqual(self.place(n=10)["status"], "resting")
        self.ex.on_trade(TK, 0.12, 10, "yes", 1001)
        self.assertEqual(self.ex.settle(TK, "no"), {"s|no": 1.0})       # 10 x (1 - 0.90)
        self.assertEqual(self.place(n=10)["status"], "resting")
        self.ex.on_trade(TK, 0.12, 10, "yes", 1001)
        self.assertEqual(self.ex.settle(TK, "yes"), {"s|no": -9.0})
        self.assertAlmostEqual(self.ex.summary("s")["realized_pnl"], -8.0)
        self.assertAlmostEqual(self.ex.summary("s")["cash"], 92.0)

    def test_truthful_cancel(self):
        r = self.place(n=2)
        self.ex.on_trade(TK, 0.12, 5, "yes", 1001)
        self.assertEqual(self.ex.cancel(r["order_id"])["outcome"], "already_gone")
        r2 = self.place(n=2)
        self.assertEqual(self.ex.cancel(r2["order_id"])["outcome"], "cancelled")
        self.assertEqual(self.ex.cancel("nope")["outcome"], "not_found")

    def test_insufficient_cash_and_grid(self):
        self.assertEqual(self.place(n=200)["status"], "rejected")
        self.assertIn("grid", self.place(price=0.905)["reason"])

    def test_state_survives_restart_and_ledger_written(self):
        r = self.place(n=10)
        self.ex.on_trade(TK, 0.12, 4, "yes", 1001)
        self.ex.save()
        ex2 = pe.PaperExchange(state_file=str(self.dir / "s.json"))
        self.assertEqual(ex2.orders[r["order_id"]].remaining, 600)
        self.assertEqual(ex2.positions["s"][f"{TK}|no"].count, 400)
        # ids continue after a restart: no collision with the restored order
        ex2.update_book(TK, book())
        self.assertNotEqual(ex2.place(pe.OrderIntent(TK, "no", 0.9, 1, "s"))["order_id"], r["order_id"])
        events = [json.loads(l)["event"] for l in open(self.dir / "l.jsonl")]
        self.assertEqual(events[:2], ["place", "fill"])

    def test_open_positions_feed_exposure_model(self):
        self.place(n=10)
        self.ex.on_trade(TK, 0.12, 10, "yes", 1001)
        pos = self.ex.open_positions("s")[0]
        self.assertEqual((pos["side"], pos["contracts"], pos["event"]), ("no", 10.0, "KXHIGHNY-26DEC21"))
        self.assertAlmostEqual(pos["price"], 0.90)

    def test_maker_fee_charged_when_series_has_maker_fees(self):
        ex = pe.PaperExchange(starting_cash=100.0, clock=lambda: 1000.0,
                              fee_params=lambda s: {"fee_type": "quadratic_with_maker_fees",
                                                    "fee_multiplier": 1.0})
        ex.update_book(TK, book())
        ex.place(pe.OrderIntent(TK, "no", 0.90, 100, "s", series="KXHIGHNY"))
        ex.update_book(TK, book(no=()))
        ex.on_trade(TK, 0.12, 100, "yes", 1001)
        self.assertEqual(ex.positions["s"][f"{TK}|no"].fees, pe.px(0.1575))   # 0.25 x 0.63


class ExecutorTests(unittest.TestCase):
    def test_rails_caps_and_halt(self):
        d = Path(tempfile.mkdtemp())
        venue = pe.PaperExchange(starting_cash=1000.0)
        rails = SafetyRails(RailConfig(budget=1000, max_loss=200, max_order_notional=20,
                                       max_market_notional=30, halt_file=str(d / "HALT"),
                                       state_file=str(d / "r.json"), ledger_file=str(d / "r.jsonl")))
        e = exe.Executor(venue, rails)
        venue.update_book(TK, book())
        self.assertEqual(e.submit([pe.OrderIntent(TK, "no", 0.9, 20, "s")], 1000)[0]["status"], "resting")
        self.assertEqual(e.submit([pe.OrderIntent(TK, "no", 0.9, 30, "s")], 1000)[0]["status"], "blocked")
        self.assertEqual(e.submit([pe.OrderIntent(TK, "no", 0.89, 15, "s")], 1000)[0]["status"], "blocked")
        (d / "HALT").write_text("x")
        r = e.submit([pe.OrderIntent(TK, "no", 0.88, 1, "s")], 1000)
        self.assertEqual(r[0]["status"], "blocked")
        self.assertEqual(venue.resting_orders(), [])          # cancel-all ran

    def test_exposure_model_blocks_oversized_event(self):
        venue = pe.PaperExchange(starting_cash=1000.0)
        venue.update_book(TK, book())
        pf_ = {"budget": 1000, "allocations": {"kalshi": 0.5}, "positions": []}
        e = exe.Executor(venue, portfolio=lambda: pf_)
        # 2% of the $500 Kalshi allocation = $10 per trade
        self.assertEqual(e.submit([pe.OrderIntent(TK, "no", 0.9, 20, "s")])[0]["status"], "blocked")
        self.assertEqual(e.submit([pe.OrderIntent(TK, "no", 0.9, 10, "s")])[0]["status"], "resting")


class LiveVenueTests(unittest.TestCase):
    def test_v2_mapping(self):
        body = kl.order_payload(pe.OrderIntent(TK, "no", 0.93, 3, "fade", client_order_id="a.b c"))
        self.assertEqual((body["side"], body["price"], body["count"]), ("ask", "0.0700", "3.00"))
        self.assertEqual(body["client_order_id"], "a-b-c")
        self.assertTrue(body["post_only"])
        self.assertEqual(body["time_in_force"], "good_till_canceled")
        self.assertNotIn("exchange_index", body)       # auto-route by ticker
        y = kl.order_payload(pe.OrderIntent(TK, "yes", 0.07, 1, "x"))
        self.assertEqual((y["side"], y["price"]), ("bid", "0.0700"))

    def test_cancel_classification(self):
        self.assertEqual(kl.classify_cancel(200, {"reduced_by": "2.00"}, None),
                         {"outcome": "cancelled", "cancelled": 2.0})
        self.assertEqual(kl.classify_cancel(404, {}, {"status": "executed"})["final_status"], "filled")
        self.assertEqual(kl.classify_cancel(404, {}, {"status": "resting"})["outcome"], "failed")
        self.assertEqual(kl.classify_cancel(404, {}, None)["outcome"], "failed")

    def test_dry_run_sends_nothing_and_live_gate(self):
        calls = []
        v = kl.LiveVenue(dry_run=True, transport=lambda *a: calls.append(a) or (201, {}))
        self.assertEqual(v.place(pe.OrderIntent(TK, "no", 0.9, 1, "s"))["status"], "dry_run")
        self.assertEqual(calls, [])
        v2 = kl.LiveVenue(dry_run=False, transport=lambda *a: calls.append(a) or (201, {}))
        os.environ.pop("KALSHI_ALLOW_LIVE", None)
        with self.assertRaises(kl.LiveTradingDisabled):
            v2.place(pe.OrderIntent(TK, "no", 0.9, 1, "s"))
        self.assertEqual(calls, [])

    def test_live_cancel_routes_by_ticker_and_reads_back(self):
        sent = []

        def transport(method, url, headers, body):
            sent.append((method, url))
            if method == "DELETE":
                return 404, {"code": "not_found"}
            return 200, {"order": {"status": "executed"}}

        class NoSign:
            def headers(self, m, p):
                return {}

        v = kl.LiveVenue(dry_run=False, signer=NoSign(), transport=transport)
        os.environ["KALSHI_ALLOW_LIVE"] = "1"
        try:
            v._tickers["O1"] = TK
            import time as _t
            orig, _t.sleep = _t.sleep, lambda s: None
            try:
                r = v.cancel("O1")
            finally:
                _t.sleep = orig
        finally:
            os.environ.pop("KALSHI_ALLOW_LIVE", None)
        self.assertEqual(r["outcome"], "already_gone")
        self.assertIn(f"market_ticker={TK}", sent[0][1])
        self.assertTrue(sent[1][1].endswith("/portfolio/orders/O1"))

    def test_signature_verifies(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path = Path(tempfile.mkdtemp()) / "k.pem"
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        s = kl.Signer("kid", str(path))
        h = s.headers("GET", "/trade-api/v2/portfolio/orders?limit=5", ts_ms=1703123456789)
        key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]),
                                b"1703123456789GET/trade-api/v2/portfolio/orders",
                                padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                            salt_length=padding.PSS.DIGEST_LENGTH),
                                hashes.SHA256())
        self.assertEqual(h["KALSHI-ACCESS-TIMESTAMP"], "1703123456789")


class FeedTests(unittest.TestCase):
    def test_feed_applies_prints_and_settles(self):
        t0 = 1_797_800_000
        ex = pe.PaperExchange(starting_cash=100.0, clock=lambda: t0)
        trades = [{"_ts": t0 + 5, "trade_id": "a", "ticker": TK,
                   "created_time": "2026-12-20T20:53:25Z", "yes_price_dollars": "0.0900",
                   "count_fp": "40.00", "taker_outcome_side": "yes"},
                  {"_ts": t0 + 5, "trade_id": "b", "ticker": "OTHER",
                   "created_time": "2026-12-20T20:53:25Z", "yes_price_dollars": "0.0100",
                   "count_fp": "40.00", "taker_outcome_side": "yes"}]
        fake = pf._FakeClient({TK: book(no=((0.91, 10.0),))}, trades,
                              {TK: {"result": "no", "status": "finalized"}})
        feed = pf.RestFeed(ex, client=fake, start_ts=t0)
        feed.watch([TK])
        feed.refresh_books()
        ex.place(pe.OrderIntent(TK, "no", 0.91, 5, "s"))
        out = feed.step()
        self.assertEqual(out["prints_applied"], 1)
        self.assertEqual(out["settled"], [(TK, "no")])
        self.assertAlmostEqual(ex.summary("s")["realized_pnl"], 0.45)


if __name__ == "__main__":
    unittest.main()
