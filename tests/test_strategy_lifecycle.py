import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "skills"
sys.path.insert(0, str(ROOT / "strategy-lifecycle" / "scripts"))

import lifecycle as lc  # noqa: E402
import gate_check as gc  # noqa: E402
import ratchet as rt  # noqa: E402
import registry as rg  # noqa: E402
import scorecard as sc  # noqa: E402

PAPER = {"stage": "paper", "rules": {"band": [0.05, 0.20]},
         "gates": {"min_trades": 300, "min_days": 14, "max_p_value": 0.05, "min_ev_per_stake": 0.0,
                   "max_top5_share": 0.5, "both_halves_positive": True},
         "kill": {"claimed_edge": 0.03, "claimed_edge_p_below": 0.02}}


def reg():
    return lc.Registry(Path(tempfile.mkdtemp()) / "lifecycle")


class StatsTests(unittest.TestCase):
    def test_poisson_binomial(self):
        self.assertAlmostEqual(lc.poisson_binomial_tail([0.5, 0.5], 1, upper=True), 0.75)
        self.assertAlmostEqual(lc.poisson_binomial_tail([0.5, 0.5], 0, upper=False), 0.25)
        # binomial(10, 0.9): P(X <= 7) = 0.0701908
        self.assertAlmostEqual(lc.poisson_binomial_tail([0.9] * 10, 7, upper=False), 0.0701908, places=6)

    def test_drawdown_and_top5(self):
        self.assertEqual(lc.max_drawdown([5, -3, -4, 10, -1]), 7)
        rows = [{"ts": i, "event": f"E{i}", "stake": 1, "pnl": p, "won": p > 0, "p_implied": 0.5}
                for i, p in enumerate([10, -2, -3])]
        self.assertEqual(lc.scorecard(rows)["top5_share"], 1.0)      # negatives never count


class SyntheticVerdicts(unittest.TestCase):
    """A zero-edge strategy must never be promoted and its claimed edge must be
    falsified; a real edge must pass. Several seeds, so no lucky draw decides."""

    def test_zero_edge_is_killed_known_edge_passes(self):
        for seed in range(5):
            r = reg()
            r.declare(dict(PAPER, name="zero", hypothesis="h"))
            r.add_results("zero", gc.synthetic(400, 0.88, 0.88, seed))
            v = lc.evaluate(r.get("zero"), r.window("zero"))
            self.assertNotEqual(v.decision, "PROMOTE", seed)
            r.declare(dict(PAPER, name="edge", hypothesis="h"))
            r.add_results("edge", gc.synthetic(400, 0.88, 0.94, seed))
            v2 = lc.evaluate(r.get("edge"), r.window("edge"))
            self.assertEqual(v2.decision, "PROMOTE", (seed, v2.failed))
        # with seed 11 the zero-edge book is killed by the pre-registered test
        r = reg()
        r.declare(dict(PAPER, name="zero", hypothesis="h"))
        r.add_results("zero", gc.synthetic(400, 0.88, 0.88, 11))
        self.assertEqual(lc.evaluate(r.get("zero"), r.window("zero")).decision, "KILL")

    def test_too_little_data_continues(self):
        r = reg()
        r.declare(dict(PAPER, name="s", hypothesis="h"))
        r.add_results("s", gc.synthetic(40, 0.88, 0.94, 1))
        self.assertEqual(lc.evaluate(r.get("s"), r.window("s")).decision, "CONTINUE")


class RegistryTests(unittest.TestCase):
    def test_frozen_after_data_and_redeclare_restarts_window(self):
        r = reg()
        r.declare(dict(PAPER, name="s", hypothesis="h"))
        r.declare(dict(PAPER, name="s", hypothesis="h2"))         # no data yet: allowed
        self.assertEqual(r.get("s")["version"], 2)
        r.add_results("s", gc.synthetic(10, 0.88, 0.9, 1))
        looser = dict(PAPER, name="s", hypothesis="h2", gates=dict(PAPER["gates"], min_trades=5))
        with self.assertRaises(lc.LifecycleError):
            r.declare(looser)
        d = r.declare(looser, redeclare_reason="typo")
        self.assertEqual(d["version"], 3)
        self.assertEqual(r.window("s"), [])                       # old data does not count
        recs = r.log.records()
        self.assertEqual(recs[-1]["kind"], "redeclare")
        self.assertEqual(recs[-1]["diff"]["gates"]["to"]["min_trades"], 5)
        self.assertEqual(r.log.verify(), (True, "ok"))

    def test_log_tamper_detected(self):
        r = reg()
        r.declare(dict(PAPER, name="s", hypothesis="h"))
        r.end("s", "killed", "test")
        lines = r.log.path.read_text().splitlines()
        rec = json.loads(lines[1])
        rec["reason"] = "something nicer"
        lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
        r.log.path.write_text("\n".join(lines) + "\n")
        ok, why = r.log.verify()
        self.assertFalse(ok)
        self.assertIn("record 2", why)

    def test_unknown_gate_and_money_stage_approval(self):
        r = reg()
        with self.assertRaises(lc.LifecycleError):
            r.declare(dict(PAPER, name="s", hypothesis="h", gates={"min_sharpe": 2}))
        r.declare(dict(PAPER, name="s", hypothesis="h"))
        with self.assertRaises(lc.LifecycleError):                 # skipping a stage
            r.promote("s", "live", {}, {"min_trades": 10}, {}, approved_by="Chase")
        with self.assertRaises(lc.LifecycleError):                 # real money, no approval
            r.promote("s", "micro_probe", {}, {"min_trades": 10}, {})
        d = r.promote("s", "micro_probe", {"ok": 1}, {"min_trades": 10}, {"max_loss": 5},
                      approved_by="Chase")
        self.assertEqual((d["stage"], d["approvals"][-1]["by"]), ("micro_probe", "Chase"))
        r.end("s", "killed", "done")
        with self.assertRaises(lc.LifecycleError):
            r.declare(dict(PAPER, name="s", hypothesis="again"))

    def test_paper_ledger_import(self):
        path = Path(tempfile.mkdtemp()) / "ledger.jsonl"
        path.write_text("\n".join(json.dumps(x) for x in [
            {"ts": 1796000000, "event": "fill", "ticker": "KXHIGHNY-26DEC22-B40.5"},
            {"ts": 1796003600, "event": "settle", "strategy": "longshot-fade",
             "ticker": "KXHIGHNY-26DEC22-B40.5", "side": "no", "result": "no", "count": 22.0,
             "cost": 19.36, "fees": 0.0, "payout": 22.0, "pnl": 2.64},
            {"ts": 1796003600, "event": "settle", "strategy": "other", "ticker": "X-Y", "side": "no",
             "result": "yes", "count": 1.0, "cost": 0.9, "fees": 0.0, "payout": 0.0, "pnl": -0.9}]))
        rows = rg.paper_ledger_results(str(path), "longshot-fade")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["won"], rows[0]["p_implied"], rows[0]["event"]),
                         (True, 0.88, "KXHIGHNY-26DEC22"))


class ReplayAndRatchet(unittest.TestCase):
    def test_replay_conversion_matches_pnl(self):
        replay = {"events": [{"event": "E1", "day": "2026-12-01", "fills": {
            "E1-A": {"contracts": 22, "price": 0.88, "fees": 0.0, "result": "no"},
            "E1-B": {"contracts": 23, "price": 0.86, "fees": 0.0, "result": "yes"}}}]}
        rows = sc.replay_results(replay)
        self.assertAlmostEqual(sum(r["pnl"] for r in rows), 22 * 0.12 - 23 * 0.86)
        self.assertEqual([r["won"] for r in rows], [True, False])

    def test_ratchet_steps(self):
        cfg = rt.RatchetConfig(steps=(1, 2, 4), unit_risk=5, min_trades=10, continuity=0.5,
                               trail_n=10, drop_below=0.0)
        win = {"ts": 0, "stake": 8.8, "pnl": 1.2, "won": True, "p_implied": 0.88}
        loss = dict(win, pnl=-8.8, won=False)
        self.assertEqual(rt.decide(cfg, 0, [win] * 12, 0.03)[0], "UP")
        self.assertEqual(rt.decide(cfg, 0, [win] * 12, None)[0], "HOLD")      # no reference
        self.assertEqual(rt.decide(cfg, 0, [win] * 12, 0.5)[0], "HOLD")       # EV below 0.5 x ref
        self.assertEqual(rt.decide(cfg, 0, [win] * 3, 0.03)[0], "HOLD")       # not enough profit
        self.assertEqual(rt.decide(cfg, 1, [win] * 8 + [loss] * 2, 0.03)[0], "DOWN")
        self.assertEqual(rt.decide(cfg, 2, [win] * 50, 0.03)[0], "HOLD")      # top step
        with self.assertRaises(lc.LifecycleError):
            rt.RatchetConfig.from_rules({"ratchet": {"steps": [2, 1]}})


if __name__ == "__main__":
    unittest.main()
