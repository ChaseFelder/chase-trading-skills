import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "risk-management"
    / "scripts"
    / "cross_market_exposure.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location("cross_market_exposure", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["cross_market_exposure"] = module
    spec.loader.exec_module(module)
    return module


cme = load_module()
LIMITS = cme.DEFAULT_LIMITS


def k(ticker, side, n, price, fees=0.0, event=None):
    pos = {"market": "kalshi", "ticker": ticker, "side": side, "contracts": n, "price": price, "fees": fees}
    if event:
        pos["event"] = event
    return pos


def lines_for(positions, events=None, budget=10_000):
    pf = {"budget": budget, "allocations": {"kalshi": 1, "stocks": 1, "crypto": 1},
          "events": events or {}, "positions": positions}
    return {l.name: l for l in cme.build_lines(pf, LIMITS)}


class TestKalshiWorstCase(unittest.TestCase):
    def test_single_yes_and_no(self):
        l = lines_for([k("A", "yes", 100, 0.30, fees=1.5), k("B", "no", 100, 0.80)])
        self.assertAlmostEqual(l["A"].worst_case, 31.5)   # 100 * 0.30 + 1.50
        self.assertAlmostEqual(l["A"].deployed, 31.5)
        self.assertAlmostEqual(l["B"].worst_case, 80.0)   # 100 * 0.80

    def test_undeclared_event_sums_max_losses(self):
        pos = [k("E-1", "no", 100, 0.90, event="E"), k("E-2", "no", 100, 0.85, event="E")]
        self.assertAlmostEqual(lines_for(pos)["E"].worst_case, 175.0)

    def test_mutually_exclusive_no_ladder(self):
        # NO on two of several brackets: at most one can resolve YES.
        pos = [k("E-1", "no", 100, 0.90, event="E"), k("E-2", "no", 100, 0.85, event="E")]
        l = lines_for(pos, {"E": {"mutually_exclusive": True}})["E"]
        # E-1 YES: -90 + 15 = -75 ; E-2 YES: +10 - 85 = -75 ; neither: +25
        self.assertAlmostEqual(l.worst_case, 75.0)
        self.assertAlmostEqual(l.deployed, 175.0)

    def test_none_of_held_scenario_matters_for_yes(self):
        pos = [k("E-1", "yes", 100, 0.40, event="E"), k("E-2", "yes", 100, 0.50, event="E")]
        # Some other bracket wins: lose both premiums = 90
        l = lines_for(pos, {"E": {"mutually_exclusive": True}})["E"]
        self.assertAlmostEqual(l.worst_case, 90.0)
        # If the two held brackets are the only outcomes: E-1 wins +60-50=+10, E-2 wins -40+50=+10
        l = lines_for(pos, {"E": {"mutually_exclusive": True, "covers_all_outcomes": True}})["E"]
        self.assertAlmostEqual(l.worst_case, 0.0)

    def test_fees_count_in_every_scenario(self):
        pos = [k("E-1", "yes", 100, 0.40, fees=2, event="E"), k("E-2", "yes", 100, 0.50, fees=2, event="E")]
        l = lines_for(pos, {"E": {"mutually_exclusive": True, "covers_all_outcomes": True}})["E"]
        self.assertAlmostEqual(l.worst_case, 0.0)  # +10 - 4 = +6 in both outcomes
        pos[0]["fees"] = pos[1]["fees"] = 6
        l = lines_for(pos, {"E": {"mutually_exclusive": True, "covers_all_outcomes": True}})["E"]
        self.assertAlmostEqual(l.worst_case, 2.0)  # +10 - 12 = -2

    def test_rejects_cents_and_bad_side(self):
        with self.assertRaises(ValueError):
            lines_for([k("A", "yes", 10, 45)])
        with self.assertRaises(ValueError):
            lines_for([k("A", "maybe", 10, 0.45)])


class TestStocksAndCrypto(unittest.TestCase):
    def test_long_stock(self):
        l = lines_for([{"market": "stocks", "symbol": "SPY", "shares": 10, "mark": 600, "stop": 590},
                       {"market": "stocks", "symbol": "QQQ", "shares": 2, "mark": 500}])
        self.assertAlmostEqual(l["SPY"].deployed, 6000)
        self.assertAlmostEqual(l["SPY"].worst_case, 100)
        self.assertAlmostEqual(l["QQQ"].worst_case, 1000)  # no stop: full value

    def test_short_stock(self):
        l = lines_for([{"market": "stocks", "symbol": "A", "shares": -5, "mark": 100, "stop": 110},
                       {"market": "stocks", "symbol": "B", "shares": -5, "mark": 100}])
        self.assertAlmostEqual(l["A"].deployed, 500)
        self.assertAlmostEqual(l["A"].worst_case, 50)
        self.assertTrue(math.isinf(l["B"].worst_case))

    def test_crypto_caps_by_token_type(self):
        l = lines_for([{"market": "crypto", "symbol": "SOL", "quantity": 2, "mark": 150,
                        "stop": 135, "token_type": "blue-chip"},
                       {"market": "crypto", "symbol": "X", "quantity": 1000, "mark": 0.1,
                        "token_type": "pumpfun"}])
        self.assertAlmostEqual(l["SOL (blue-chip)"].worst_case, 30)
        self.assertAlmostEqual(l["SOL (blue-chip)"].cap_pct, 0.10)
        self.assertAlmostEqual(l["X (pumpfun)"].cap_pct, 0.005)
        self.assertAlmostEqual(l["X (pumpfun)"].worst_case, 100)


class TestChecks(unittest.TestCase):
    def portfolio(self, positions, **kw):
        pf = {"budget": 10_000, "allocations": {"kalshi": 0.5, "stocks": 0.3, "crypto": 0.2},
              "positions": positions}
        pf.update(kw)
        return pf

    def statuses(self, pf):
        return {c.name: c.status for c in cme.run_checks(pf, cme.build_lines(pf, LIMITS), LIMITS)}

    def test_allocation_and_size(self):
        pf = self.portfolio([{"market": "stocks", "symbol": "SPY", "shares": 6, "mark": 600, "stop": 590}])
        st = self.statuses(pf)
        self.assertEqual(st["stocks allocation"], "BREACH")  # 3600 > 3000
        self.assertEqual(st["size SPY"], "BREACH")           # 3600 > 1000
        self.assertEqual(st["total deployed"], "OK")

    def test_missing_allocation_is_breach(self):
        pf = self.portfolio([k("A", "yes", 10, 0.5)], allocations={"stocks": 1})
        self.assertEqual(self.statuses(pf)["kalshi allocation"], "BREACH")

    def test_kalshi_size_uses_worst_case(self):
        # Deployed 1,750 but exclusive NO ladder worst case 750: under the 1,000 cap.
        pos = [k("E-1", "no", 1000, 0.90, event="E"), k("E-2", "no", 1000, 0.85, event="E")]
        pf = self.portfolio(pos, events={"E": {"mutually_exclusive": True}})
        self.assertEqual(self.statuses(pf)["size E"], "OK")  # 750 <= 900 (WARN line)
        pf["events"] = {}
        self.assertEqual(self.statuses(pf)["size E"], "BREACH")  # 1,750 summed

    def test_max_loss(self):
        pf = self.portfolio([k("A", "yes", 1000, 0.5)], max_loss=400)
        self.assertEqual(self.statuses(pf)["total worst case vs max_loss"], "BREACH")
        pf["max_loss"] = 600
        self.assertEqual(self.statuses(pf)["total worst case vs max_loss"], "OK")


class TestPreTrade(unittest.TestCase):
    def test_per_trade_limit_and_new_breach(self):
        pf = {"budget": 10_000, "allocations": {"kalshi": 0.5, "stocks": 0.3, "crypto": 0.2},
              "positions": []}
        ok, _ = cme.check_new_position(pf, k("A", "yes", 500, 0.18, fees=4), LIMITS)  # $94 <= $100
        self.assertTrue(ok)
        ok, problems = cme.check_new_position(pf, k("A", "yes", 500, 0.20, fees=4), LIMITS)  # $104
        self.assertFalse(ok)
        self.assertIn("2%", problems[0])
        ok, problems = cme.check_new_position(
            pf, {"market": "stocks", "symbol": "T", "shares": -1, "mark": 50}, LIMITS)
        self.assertFalse(ok)
        self.assertTrue(any("stop T" in p for p in problems))


class TestCli(unittest.TestCase):
    def test_demo_and_input(self):
        res = subprocess.run([sys.executable, str(SCRIPT_PATH), "--demo"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("$134.00", res.stdout)  # NYC NO ladder worst case
        path = Path(tempfile.mkdtemp()) / "pf.json"
        path.write_text(json.dumps({"budget": 1000, "allocations": {"kalshi": 1},
                                    "positions": [k("A", "yes", 10, 45)]}))
        res = subprocess.run([sys.executable, str(SCRIPT_PATH), "--input", str(path)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 1)
        self.assertIn("Input error", res.stdout)


if __name__ == "__main__":
    unittest.main()
