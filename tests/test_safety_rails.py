import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "prediction-market-live-ops"
    / "scripts"
    / "safety_rails.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location("safety_rails", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["safety_rails"] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


sr = load_module()
MONDAY = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)  # a Monday


class RailsTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.now = [MONDAY]

    def config(self, **overrides):
        kw = dict(budget=1000.0, max_loss=200.0,
                  halt_file=str(self.dir / "HALT"),
                  state_file=str(self.dir / "state.json"),
                  ledger_file=str(self.dir / "ledger.jsonl"))
        kw.update(overrides)
        return sr.RailConfig(**kw)

    def rails(self, **overrides):
        return sr.SafetyRails(self.config(**overrides), clock=lambda: self.now[0])

    def advance(self, **kw):
        self.now[0] += timedelta(**kw)

    def ledger_events(self):
        path = self.dir / "ledger.jsonl"
        return [json.loads(line)["event"] for line in path.read_text().splitlines()]


class TestHaltFile(RailsTestCase):
    def test_halt_file_stands_down_and_cancels(self):
        r = self.rails()
        self.assertEqual(r.pre_batch(1000).action, sr.ALLOW)
        (self.dir / "HALT").write_text("stop")
        d = r.pre_batch(1000)
        self.assertEqual(d.action, sr.STAND_DOWN)
        self.assertTrue(d.cancel_all)
        self.assertFalse(d.allow_new)
        (self.dir / "HALT").unlink()
        self.assertEqual(r.pre_batch(1000).action, sr.ALLOW)


class TestDailyLoss(RailsTestCase):
    def test_trips_at_limit_and_expires_at_utc_midnight(self):
        r = self.rails()
        r.pre_batch(1000)
        self.assertEqual(r.pre_batch(951).action, sr.ALLOW)  # 4.9%
        d = r.pre_batch(950)                                 # exactly 5%
        self.assertEqual(d.action, sr.BLOCK_NEW)
        self.assertFalse(d.cancel_all)
        self.advance(hours=9, minutes=59)                    # 23:59 same day
        self.assertEqual(r.pre_batch().action, sr.BLOCK_NEW)
        self.advance(minutes=1)                              # 00:00 next day
        self.assertEqual(r.pre_batch(950).action, sr.ALLOW)  # new daily baseline


class TestWeeklyLoss(RailsTestCase):
    def test_halts_48h_and_trips_once_per_week(self):
        r = self.rails()
        r.pre_batch(1000)
        self.advance(days=1)
        r.pre_batch(960)
        self.advance(days=1)
        d = r.pre_batch(900)  # 10% below Monday's baseline; daily loss 6% too
        self.assertEqual(d.action, sr.HALT)
        self.assertTrue(d.cancel_all)
        self.advance(hours=47)
        self.assertEqual(r.pre_batch().action, sr.HALT)
        self.advance(hours=1)
        self.assertEqual(r.pre_batch(900).action, sr.ALLOW)  # same week: no re-trip
        self.advance(days=4)                                 # next week, new baseline
        self.assertEqual(r.pre_batch(900).action, sr.ALLOW)
        self.advance(hours=1)
        self.assertEqual(r.pre_batch(890).action, sr.ALLOW)


class TestDrawdown(RailsTestCase):
    def test_drawdown_from_peak_needs_manual_reset(self):
        r = self.rails(daily_loss_pct=1.0, weekly_loss_pct=1.0, max_loss=1000.0)
        r.pre_batch(1000)
        r.pre_batch(1200)  # new peak
        self.assertEqual(r.pre_batch(1021).action, sr.ALLOW)    # 14.9%
        self.assertEqual(r.pre_batch(1020).action, sr.BLOCK_NEW)  # 15.0%
        self.advance(days=30)
        self.assertEqual(r.pre_batch(1020).action, sr.BLOCK_NEW)  # no auto-expiry
        self.assertTrue(r.reset("drawdown", note="reviewed"))
        self.assertEqual(r.state["peak"], 1020)
        self.assertEqual(r.pre_batch(1020).action, sr.ALLOW)
        self.assertFalse(r.reset("drawdown"))


class TestLosingStreak(RailsTestCase):
    def test_seven_losses_halt_24h(self):
        r = self.rails()
        r.pre_batch(1000)
        for _ in range(6):
            r.record_trade_result(-1)
        r.record_trade_result(0)          # scratch trade: streak unchanged
        self.assertEqual(r.pre_batch().action, sr.ALLOW)
        r.record_trade_result(-1)         # 7th loss
        d = r.pre_batch()
        self.assertEqual(d.action, sr.HALT)
        self.advance(hours=24)
        self.assertEqual(r.pre_batch().action, sr.ALLOW)

    def test_win_resets_streak(self):
        r = self.rails()
        for _ in range(6):
            r.record_trade_result(-1)
        r.record_trade_result(+1)
        for _ in range(6):
            r.record_trade_result(-1)
        self.assertEqual(r.pre_batch(1000).action, sr.ALLOW)


class TestEquityFloor(RailsTestCase):
    def test_floor_stands_down_and_survives_restart(self):
        r = self.rails(daily_loss_pct=1.0, weekly_loss_pct=1.0, max_drawdown_pct=1.0)
        r.pre_batch(1000)                                  # floor = 800
        self.assertEqual(r.pre_batch(801).action, sr.ALLOW)
        self.assertEqual(r.pre_batch(800).action, sr.STAND_DOWN)
        restarted = self.rails(daily_loss_pct=1.0, weekly_loss_pct=1.0, max_drawdown_pct=1.0)
        d = restarted.pre_batch()
        self.assertEqual(d.action, sr.STAND_DOWN)
        self.assertTrue(d.cancel_all)
        self.assertEqual(restarted.state["floor"], 800)


class TestCashFlows(RailsTestCase):
    def test_recorded_deposit_does_not_add_loss_room(self):
        r = self.rails()
        r.pre_batch(1000)
        r.record_cash_flow(500, note="top-up")
        self.assertEqual(r.state["floor"], 1300)
        self.assertEqual(r.pre_batch(1451).action, sr.ALLOW)
        self.assertEqual(r.pre_batch(1450).action, sr.BLOCK_NEW)  # 5% of budget lost today

    def test_unexplained_jump_is_treated_as_deposit(self):
        r = self.rails()
        r.pre_batch(1000)
        r.pre_batch(1500)  # +500 > 20% of budget
        self.assertEqual(r.state["floor"], 1300)
        self.assertEqual(r.state["day_baseline"], 1500)
        self.assertIn("anomaly", self.ledger_events())

    def test_gain_below_jump_threshold_is_profit(self):
        r = self.rails()
        r.pre_batch(1000)
        r.pre_batch(1150)
        self.assertEqual(r.state["floor"], 800)
        self.assertEqual(r.state["peak"], 1150)

    def test_unexplained_drop_is_never_explained_away(self):
        r = self.rails()
        r.pre_batch(1000)
        d = r.pre_batch(500)  # unrecorded withdrawal looks like a loss: fail safe
        self.assertEqual(d.action, sr.STAND_DOWN)


class TestOrderCaps(RailsTestCase):
    def test_caps_reject_and_log(self):
        r = self.rails(max_order_contracts=50, max_order_notional=20, max_market_notional=100)
        self.assertEqual(r.check_order("M", 50, 20, 100), (True, []))
        ok, problems = r.check_order("M", 51, 20.5, 100.5)
        self.assertFalse(ok)
        self.assertEqual(len(problems), 3)
        self.assertIn("anomaly", self.ledger_events())

    def test_no_caps_configured_accepts(self):
        r = self.rails()
        self.assertEqual(r.check_order("M", 10_000, 10_000, 10_000), (True, []))


class TestConfigValidation(unittest.TestCase):
    def test_rejects_bad_config(self):
        with self.assertRaises(ValueError):
            sr.RailConfig(budget=0, max_loss=1)
        with self.assertRaises(ValueError):
            sr.RailConfig(budget=100, max_loss=150)
        with self.assertRaises(ValueError):
            sr.RailConfig(budget=100, max_loss=10, daily_loss_pct=5)


class TestCli(RailsTestCase):
    def test_check_writes_halt_file_on_halt(self):
        cfg = {"budget": 1000, "max_loss": 200,
               "halt_file": str(self.dir / "HALT"),
               "state_file": str(self.dir / "state.json"),
               "ledger_file": str(self.dir / "ledger.jsonl")}
        cfg_path = self.dir / "rails.json"
        cfg_path.write_text(json.dumps(cfg))
        run = lambda eq: subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "check", "--config", str(cfg_path), "--equity", str(eq)],
            capture_output=True, text=True)
        self.assertEqual(run(1000).returncode, 0)
        self.assertFalse((self.dir / "HALT").exists())
        res = run(790)  # below the $800 floor
        self.assertEqual(res.returncode, 2)
        self.assertEqual(json.loads(res.stdout)["action"], "STAND_DOWN")
        self.assertTrue((self.dir / "HALT").exists())


if __name__ == "__main__":
    unittest.main()
