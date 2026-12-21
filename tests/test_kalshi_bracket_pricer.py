import math
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(ROOT / "kalshi-bracket-pricer" / "scripts"))

import bracket_probs as bp  # noqa: E402
import calibrate as cal  # noqa: E402
import edge_scan as es  # noqa: E402
import vol_inputs as vi  # noqa: E402


class DistributionTests(unittest.TestCase):
    def test_normal_cdf(self):
        self.assertAlmostEqual(bp.norm_cdf(0), 0.5)
        self.assertAlmostEqual(bp.norm_cdf(1.959964), 0.975, places=6)
        self.assertAlmostEqual(bp.norm_cdf(-1.644854), 0.05, places=6)

    def test_t_cdf_textbook_quantiles(self):
        for t, nu, want in [(2.015048, 5, 0.95), (1.0, 1, 0.75), (3.182446, 3, 0.975),
                            (2.228139, 10, 0.975), (-1.812461, 10, 0.05), (0.0, 7, 0.5),
                            (2.570582, 5, 0.975), (1.959964, 1e6, 0.975)]:
            self.assertAlmostEqual(bp.t_cdf(t, nu), want, places=6, msg=(t, nu))

    def test_t_is_variance_matched(self):
        # numerically integrate z^2 dF over the scaled t: variance must be 1
        m = bp.Model("t", "level", 0.0, 1.0, nu=5)
        xs = [i / 200 for i in range(-8000, 8001)]
        var = sum(((a + b) / 2) ** 2 * (m.cdf(b) - m.cdf(a)) for a, b in zip(xs, xs[1:]))
        self.assertAlmostEqual(var, 1.0, delta=0.02)

    def test_lognormal_martingale(self):
        m = bp.log_model(100.0, 0.8, 0.25)
        xs = [i / 10 for i in range(1, 6000)]
        mean = sum((a + b) / 2 * (m.cdf(b) - m.cdf(a)) for a, b in zip(xs, xs[1:]))
        self.assertAlmostEqual(mean, 100.0, delta=0.1)


class BracketTests(unittest.TestCase):
    def test_sum_to_one_and_symmetry(self):
        rows = bp.bracket_probs(bp.demo_markets(), bp.log_model(45500, 0.55, 6 / 8760))
        self.assertAlmostEqual(sum(r["p_model"] for r in rows), 1.0, places=12)
        t_rows = bp.bracket_probs(bp.demo_markets(), bp.log_model(45500, 0.55, 6 / 8760, "t"))
        self.assertAlmostEqual(sum(r["p_model"] for r in t_rows), 1.0, places=9)
        # t moves mass from shoulders to centre and tails
        by = lambda rs: {r["ticker"].rsplit("-", 1)[1]: r["p_model"] for r in rs}
        n, t = by(rows), by(t_rows)
        self.assertGreater(t["B45250"], n["B45250"])
        self.assertGreater(t["T43999.99"], n["T43999.99"])
        self.assertLess(t["B44250"], n["B44250"])

    def test_whole_degree_weather_matches_hand_calculation(self):
        ms = [{"ticker": "T40", "strike_type": "less", "cap_strike": 40},
              {"ticker": "B40.5", "strike_type": "between", "floor_strike": 40, "cap_strike": 41},
              {"ticker": "T41", "strike_type": "greater", "floor_strike": 41}]
        rows = {r["ticker"]: r for r in bp.bracket_probs(ms, bp.Model("normal", "level", 40.5, 1.0))}
        # B40.5 wins on 40 or 41 -> (39.5, 41.5) under N(40.5, 1): 2*Phi(1) - 1
        self.assertAlmostEqual(rows["B40.5"]["p_model"], 2 * bp.norm_cdf(1) - 1, places=12)
        self.assertEqual((rows["T40"]["hi"], rows["T41"]["lo"]), (39.5, 41.5))

    def test_nested_ladder_refused(self):
        ms = [{"ticker": f"T{k}", "strike_type": "greater", "floor_strike": k} for k in (40, 41, 42)]
        with self.assertRaises(ValueError):
            bp.bracket_probs(ms, bp.Model("normal", "level", 41, 1))

    def test_bad_models_refused(self):
        with self.assertRaises(ValueError):
            bp.Model("t", "level", 0, 1, nu=2)
        with self.assertRaises(ValueError):
            bp.log_model(100, 0.5, 0.0)


class HorizonTests(unittest.TestCase):
    def test_trading_minutes(self):
        fri_close = datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)   # 16:00 EST Friday
        mon_close = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
        self.assertEqual(bp.trading_minutes(fri_close, mon_close), 390)
        mon_noon = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)    # 12:00 EST
        self.assertEqual(bp.trading_minutes(mon_noon, mon_close), 240)
        self.assertAlmostEqual(bp.horizon_years(fri_close, mon_close, "equity"), 1 / 252)
        self.assertAlmostEqual(bp.horizon_years(mon_noon, mon_close, "crypto"), 4 / 8760)
        july = datetime(2026, 7, 6, 13, 30, tzinfo=timezone.utc)          # 09:30 EDT
        self.assertEqual(bp.trading_minutes(july, datetime(2026, 7, 6, 20, 0, tzinfo=timezone.utc)), 390)


class VolInputTests(unittest.TestCase):
    def test_parsers(self):
        candles = [[1000 + 3600 * i, 0, 0, 0, 100 * math.exp(0.01 * (-1) ** i), 1] for i in range(11)]
        rv, n = vi.realized_vol_from_candles(list(reversed(candles)), 24 * 365)
        self.assertEqual(n, 10)
        self.assertAlmostEqual(rv, 0.02 * math.sqrt(10 / 9) * math.sqrt(8760), places=9)
        v, t = vi.parse_dvol({"result": {"data": [[1797822000000, 1, 1, 1, 69.99],
                                                  [1797814800000, 1, 1, 1, 50.0]]}})
        self.assertEqual(v, 0.6999)
        self.assertEqual(t.hour, 3)
        csv = "DATE,OPEN,HIGH,LOW,CLOSE\n12/18/2026,21.19,21.19,17.15,17.39\n12/17/2026,1,1,1,20.38\n"
        self.assertEqual(vi.parse_cboe_csv(csv), (0.1739, "2026-12-18"))
        self.assertAlmostEqual(vi.cboe_history(csv)["2026-12-17"], 0.2038)


class EdgeTests(unittest.TestCase):
    def test_edge_rows(self):
        probs = [{"ticker": "A", "p_model": 0.30, "lo": 0, "hi": 1},
                 {"ticker": "B", "p_model": 0.70, "lo": 1, "hi": 2}]
        rows = {r["ticker"]: r for r in es.edge_rows(probs, {"A": (0.08, 0.10), "B": (0.88, 0.90)},
                                                     0.15, 10)}
        # take YES on A at 0.10: fee ceil(0.07*10*0.1*0.9 = 0.063 -> 0.07) / 10
        self.assertAlmostEqual(rows["A"]["take_yes"], 0.30 - 0.10 - 0.007)
        self.assertEqual(rows["A"]["flag"], "TAKE YES")
        # take NO on B at no_ask 0.12: (1 - 0.70) - 0.12 - 0.008
        self.assertAlmostEqual(rows["B"]["take_no"], 0.30 - 0.12 - 0.008)
        self.assertEqual(rows["B"]["flag"], "TAKE NO (model fade)")
        self.assertIsNone(rows["A"]["rest_yes"])           # 0.15 is above the 0.10 ask: take instead
        self.assertEqual(rows["B"]["rest_yes"], 0.55)      # floor((0.70 - 0.15) * 100) / 100

    def test_walk_asks(self):
        no_bids = [(0.92, 5), (0.90, 10)]                  # YES asks 0.08 x5, 0.10 x10
        self.assertAlmostEqual(es.walk_asks(no_bids, 10), (5 * 0.08 + 5 * 0.10) / 10)
        self.assertIsNone(es.walk_asks(no_bids, 20))


class CalibrationTests(unittest.TestCase):
    def test_fit_finds_wider_vol(self):
        r = cal.run(cal.demo_events(), 1)
        self.assertGreater(r["fitted"]["vol_multiplier"], 1.0)
        self.assertEqual(r["holdout_months"], ["2026-12"])
        self.assertLess(r["holdout"]["log_loss"], r["holdout_unfitted_normal_k1"]["log_loss"])

    def test_scores(self):
        self.assertAlmostEqual(cal.log_loss(0.5), math.log(2))
        self.assertAlmostEqual(cal.log_loss(0.0), -math.log(cal.EPS))
        rel = cal.reliability([(0.01, 0), (0.03, 1), (0.04, 0)])
        self.assertEqual([b["n"] for b in rel], [1, 2])

    def test_coinbase_hours_alignment(self):
        rows = [[3600 * h, 0, 0, 0, 100.0 + h, 1] for h in range(0, 200)]
        fake = lambda product, g, s, e: [r for r in rows if s <= r[0] < e]
        cb = cal.CoinbaseHours("BTC-USD", 0, 3600 * 199, fetch=fake)
        # the candle that STARTS at 10h closes at 11h: price at T=11h is 110
        self.assertEqual(cb.at(3600 * 11), 110.0)
        self.assertEqual(cb.at(3600 * 11 + 1800), 110.0)        # mid-hour: last closed candle
        self.assertIsNone(cb.realized(3600 * 100))               # needs 168 hours before T
        self.assertIsNotNone(cb.realized(3600 * 190))


if __name__ == "__main__":
    unittest.main()
