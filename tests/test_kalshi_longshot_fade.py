import sys
import tempfile
import unittest
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(ROOT / "kalshi-longshot-fade" / "scripts"))

import build_ladder as bl  # noqa: E402
import scan_events as se  # noqa: E402
import fade_strategy as fs  # noqa: E402
import replay_fade as rf  # noqa: E402

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def demo_scan(cfg=None):
    ev, markets = se.demo_event()
    return asdict(se.scan_event(ev, markets, NOW, cfg or se.ScanConfig()))


class ScanTests(unittest.TestCase):
    def test_band_selection_and_skip_reasons(self):
        s = demo_scan()
        self.assertTrue(s["selected"])
        self.assertEqual(sorted(c["ticker"].rsplit("-", 1)[1] for c in s["candidates"]),
                         ["B40.5", "B46.5"])                 # mids 0.115 and 0.135
        reasons = dict(s["skips"])
        self.assertIn("no YES bid", reasons["KXHIGHNY-26DEC22-T47"])
        self.assertIn("outside band", reasons["KXHIGHNY-26DEC22-T40"])   # mid 0.04

    def test_time_window_and_nested_ladders_skipped(self):
        ev, markets = se.demo_event()
        late = se.scan_event(ev, markets, datetime(2026, 12, 23, 4, 30, tzinfo=timezone.utc),
                             se.ScanConfig())
        self.assertFalse(late.selected)
        self.assertIn("min", late.skips[0][1])
        nested = [dict(m, strike_type="greater", floor_strike=40 + i, cap_strike=None)
                  for i, m in enumerate(markets)]
        s = se.scan_event(ev, nested, NOW, se.ScanConfig())
        self.assertFalse(s.selected)
        self.assertIn("not a partition", s.skips[0][1])


class LadderTests(unittest.TestCase):
    cfg = bl.LadderConfig()

    def test_no_price_join_improve_and_band(self):
        # yes 0.10/0.13: best NO bid 0.87, NO ask 0.90, spread 3c -> improve to 0.88
        self.assertEqual(bl.no_bid_price(0.10, 0.13, self.cfg)[0], 0.88)
        # yes 0.10/0.11: spread 1c -> join 0.89, still below NO ask 0.90
        self.assertEqual(bl.no_bid_price(0.10, 0.11, self.cfg)[0], 0.89)
        # yes 0.21/0.23 -> NO 0.77 (or 0.78) is below band floor 0.80
        self.assertIsNone(bl.no_bid_price(0.21, 0.24, self.cfg)[0])
        # yes 0.02/0.04 -> NO 0.96 above band ceiling 0.95
        self.assertIsNone(bl.no_bid_price(0.02, 0.04, self.cfg)[0])

    def test_kelly(self):
        self.assertEqual(bl.kelly_contracts_no(0.90, 0.12, 1000, 0.25), 0.0)  # p_win 0.88 < 0.90
        # p_win 0.95, q 0.88: f* = 0.07/0.12 = 0.5833; quarter = 0.1458 * 1000 / 0.88
        self.assertAlmostEqual(bl.kelly_contracts_no(0.88, 0.05, 1000, 0.25), 165.719, places=2)

    def test_event_cap_holds_and_is_tight(self):
        s = demo_scan()
        cfg = bl.LadderConfig(max_order_notional=20, event_loss_cap=20)
        out = bl.build_ladder(s, cfg)
        self.assertLessEqual(out["worst_case"], 20 + 1e-9)
        counts = {i.ticker.rsplit("-", 1)[1]: (i.price, i.count) for i in out["intents"]}
        self.assertEqual(counts, {"B40.5": (0.88, 22.0), "B46.5": (0.86, 23.0)})
        # worst case by hand: B46.5 hits -> lose 23*0.86, win 22*0.12 = 19.78 - 2.64 = 17.14
        self.assertAlmostEqual(out["worst_case"], 17.14, places=2)
        tight = bl.build_ladder(s, bl.LadderConfig(max_order_notional=20, event_loss_cap=5))
        self.assertLessEqual(tight["worst_case"], 5 + 1e-9)
        self.assertTrue(all(i.post_only and i.side == "no" for i in tight["intents"]))

    def test_existing_exposure_counts(self):
        s = demo_scan()
        held = [{"ticker": "KXHIGHNY-26DEC22-B46.5", "side": "no", "contracts": 20, "price": 0.86}]
        out = bl.build_ladder(s, bl.LadderConfig(event_loss_cap=20), existing=held)
        self.assertLessEqual(out["worst_case"], 20 + 1e-9)

    def test_kelly_requires_measured_rate(self):
        out = bl.build_ladder(demo_scan(), bl.LadderConfig(), bankroll=1000, p_yes_by_band={})
        self.assertEqual(out["intents"], [])
        self.assertTrue(all("no measured hit rate" in why for _, why in out["skips"]))


class StrategyTests(unittest.TestCase):
    def test_plan_places_then_requotes_and_pulls(self):
        strat = fs.LongshotFade()
        s = demo_scan()
        first = strat.plan([s], [], [], NOW)
        self.assertEqual(len(first["place"]), 2)
        resting = [{"order_id": f"o{n}", "ticker": i.ticker, "side": "no", "price": i.price,
                    "remaining": i.count} for n, i in enumerate(first["place"])]
        same = strat.plan([s], resting, [], NOW)
        self.assertEqual((same["place"], same["cancel"]), ([], []))
        # ask down 1c only: spread 3c -> 2c, so improving stops but the join price is the
        # same (0.88 / 0.86): no requote
        tighter = dict(s, candidates=[dict(c, yes_ask=round(c["yes_ask"] - 0.01, 2))
                                      for c in s["candidates"]])
        self.assertEqual(strat.plan([tighter], resting, [], NOW)["cancel"], [])
        moved = dict(s, candidates=[dict(c, yes_bid=round(c["yes_bid"] + 0.02, 2),
                                         yes_ask=round(c["yes_ask"] + 0.02, 2))
                                    for c in s["candidates"]])
        re = strat.plan([moved], resting, [], NOW)
        self.assertEqual(len(re["cancel"]), 2)
        self.assertTrue(all("requote" in why for _, why in re["cancel"]))
        closing = dict(s, hours_to_close=0.25)
        pulled = strat.plan([closing], resting, [], NOW)
        self.assertEqual(len(pulled["cancel"]), 2)
        self.assertEqual(pulled["place"], [])
        gone = strat.plan([], resting, [], NOW)
        self.assertEqual(len(gone["cancel"]), 2)


class ReplayTests(unittest.TestCase):
    def test_guards(self):
        self.assertAlmostEqual(rf.poisson_binomial_cdf([0.5, 0.5], 0), 0.25)
        self.assertAlmostEqual(rf.poisson_binomial_cdf([0.1] * 10, 10), 1.0)
        self.assertAlmostEqual(rf.poisson_binomial_cdf([0.1, 0.2], 1), 1 - 0.02)
        self.assertEqual(rf.top_share([5, 3, 2, -4], 1), 0.5)
        self.assertEqual(rf.top_share([-1, -2], 1), 0.0)
        train, hold = rf.split_days([f"2026-12-{d:02d}" for d in range(1, 11)])
        self.assertEqual(len(train), 7)
        self.assertLess(max(train), min(hold))           # chronological

    def test_demo_replay_end_to_end(self):
        db = str(Path(tempfile.mkdtemp()) / "t.sqlite")
        rf.demo_db(db)
        con = rf.store.connect(db)
        fee = lambda s: {"fee_type": "quadratic", "fee_multiplier": 1.0}
        res = [rf.replay_event(con, ev, 12, 30, 60, se.ScanConfig(min_hours=0, max_hours=1e9),
                               bl.LadderConfig(event_loss_cap=20), 0.0, fee)
               for ev in ("KXHIGHNY-26DEC01", "KXHIGHNY-26DEC02")]
        for r in res:
            self.assertEqual(set(r["fills"]), {r["event"] + "-B40.5", r["event"] + "-B46.5"})
            # both NOs win: 22*(1-0.88) + 23*(1-0.86), no maker fee
            self.assertAlmostEqual(r["pnl"], 22 * 0.12 + 23 * 0.14, places=6)
        # demo prints go THROUGH our price, so queue ahead does not matter...
        args = (12, 30, 60, se.ScanConfig(min_hours=0, max_hours=1e9),
                bl.LadderConfig(event_loss_cap=20))
        through = rf.replay_event(con, "KXHIGHNY-26DEC01", *args, 1000.0, fee)
        self.assertEqual(len(through["fills"]), 2)
        # ...but a print exactly AT our price fills only after the queue ahead
        con.execute("UPDATE trades SET yes_price = 0.12 WHERE ticker LIKE '%DEC01-B40.5'")
        con.execute("UPDATE trades SET yes_price = 0.14 WHERE ticker LIKE '%DEC01-B46.5'")
        self.assertEqual(rf.replay_event(con, "KXHIGHNY-26DEC01", *args, 1000.0, fee)["fills"], {})
        part = rf.replay_event(con, "KXHIGHNY-26DEC01", *args, 30.0, fee)["fills"]
        self.assertEqual({k[-5:]: v["contracts"] for k, v in part.items()},
                         {"B40.5": 20.0, "B46.5": 20.0})       # 50-contract print, 30 ahead
        rep = rf.report(res)
        self.assertEqual(rep["yes_hits"]["observed"], 0)
        self.assertTrue(rep["holdout"]["both_positive"])

    def test_no_lookahead_quotes(self):
        db = str(Path(tempfile.mkdtemp()) / "t.sqlite")
        rf.demo_db(db)
        con = rf.store.connect(db)
        tk = "KXHIGHNY-26DEC01-B40.5"
        t_candle = 1_796_000_000 - 13 * 3600
        self.assertEqual(rf.asof_quotes(con, [tk], t_candle - 1, 60)[tk], (None, None))
        self.assertEqual(rf.asof_quotes(con, [tk], t_candle, 60)[tk], (0.10, 0.13))


if __name__ == "__main__":
    unittest.main()
