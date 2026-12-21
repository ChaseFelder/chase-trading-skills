import gzip
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "kalshi-history" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import kalshi_public as kp  # noqa: E402
import kalshi_store as ks  # noqa: E402
import event_overround as eo  # noqa: E402
import record_trades as rt  # noqa: E402
import fetch_candles as fc  # noqa: E402
import fetch_settled_markets as fsm  # noqa: E402


class FakeResponse:
    def __init__(self, body, headers=None):
        self._body = json.dumps(body).encode()
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class SettlementTests(unittest.TestCase):
    def test_strike_types_match_kalshi_rules(self):
        # KXHIGHNY-26DEC19, high was 41F; Kalshi settled B40.5 YES, all others NO
        self.assertFalse(kp.yes_wins("less", None, 40, 41))
        self.assertTrue(kp.yes_wins("between", 40, 41, 41))     # cap inclusive
        self.assertTrue(kp.yes_wins("between", 40, 41, 40))     # floor inclusive
        self.assertFalse(kp.yes_wins("between", 42, 43, 41))
        self.assertFalse(kp.yes_wins("greater", 47, None, 47))  # strictly greater
        self.assertTrue(kp.yes_wins("greater", 47, None, 48))
        self.assertTrue(kp.yes_wins("less", None, 40, 39))
        self.assertFalse(kp.yes_wins("less", None, 40, 40))
        self.assertTrue(kp.yes_wins("greater_or_equal", 47, None, 47))
        self.assertTrue(kp.yes_wins("less_or_equal", None, 40, 40))
        self.assertIsNone(kp.yes_wins("functional", None, None, 1))

    def test_check_result_flags_half_open_misread(self):
        m = {"result": "yes", "strike_type": "between", "floor_strike": 40,
             "cap_strike": 41, "expiration_value": "41.00"}
        self.assertEqual(kp.check_result(m)["status"], "ok")
        misread = dict(m, cap_strike=40.99)     # [40, 41) read as half-open
        self.assertEqual(kp.check_result(misread)["status"], "MISMATCH")
        self.assertEqual(kp.check_result(dict(m, result=""))["status"], "unchecked")

    def test_settle_interval_tiles_weather_grid(self):
        ms = fsm.demo_markets()
        part = kp.event_partition(ms)
        self.assertTrue(part["is_partition"])
        self.assertEqual(part["tick"], "1")
        self.assertEqual(kp.settle_interval("between", 40, 41, 1), (39.5, 41.5))
        self.assertEqual(kp.settle_interval("greater", 47, None, 1), (47.5, float("inf")))
        self.assertEqual(kp.settle_interval("less", None, 40, 1), (float("-inf"), 39.5))

    def test_settle_interval_sp500_and_btc_grids(self):
        sp = [{"ticker": "L", "strike_type": "less", "cap_strike": 7500},
              {"ticker": "B1", "strike_type": "between", "floor_strike": 7500, "cap_strike": 7524.9999},
              {"ticker": "B2", "strike_type": "between", "floor_strike": 7525, "cap_strike": 7549.9999},
              {"ticker": "G", "strike_type": "greater", "floor_strike": 7549.9999}]
        part = kp.event_partition(sp)
        self.assertTrue(part["is_partition"], part)
        self.assertEqual(part["tick"], "0.0001")
        btc = [{"ticker": "L", "strike_type": "less", "cap_strike": 55500},
               {"ticker": "B", "strike_type": "between", "floor_strike": 55500, "cap_strike": 55749.99},
               {"ticker": "G", "strike_type": "greater", "floor_strike": 55749.99}]
        self.assertTrue(kp.event_partition(btc)["is_partition"])

    def test_partition_detects_gap_and_ladder(self):
        gap = [{"ticker": "L", "strike_type": "less", "cap_strike": 40},
               {"ticker": "B", "strike_type": "between", "floor_strike": 42, "cap_strike": 43},
               {"ticker": "G", "strike_type": "greater", "floor_strike": 43}]
        self.assertFalse(kp.event_partition(gap)["is_partition"])
        ladder = [{"ticker": f"T{k}", "strike_type": "greater", "floor_strike": k} for k in (100, 200, 300)]
        self.assertFalse(kp.event_partition(ladder)["is_partition"])


class ParsingTests(unittest.TestCase):
    def test_orderbook_fp_is_reordered_best_first(self):
        resp = {"orderbook_fp": {"yes_dollars": [["0.0100", "200.00"], ["0.4200", "13.00"]],
                                 "no_dollars": [["0.0100", "100.00"], ["0.5600", "17.00"]]}}
        book = kp.parse_orderbook(resp)
        self.assertEqual(book["yes"][0], (0.42, 13.0))
        top = kp.top_of_book(book)
        self.assertEqual(top["yes_ask"], 0.44)    # 1 - best NO bid 0.56
        self.assertEqual(top["no_ask"], 0.58)     # 1 - best YES bid 0.42

    def test_legacy_cent_orderbook(self):
        book = kp.parse_orderbook({"orderbook": {"yes": [[42, 5]], "no": [[56, 3]]}})
        self.assertEqual(book["yes"][0], (0.42, 5.0))

    def test_trade_parsing_prefers_outcome_side(self):
        raw = {"trade_id": "x", "ticker": "T", "created_time": "2026-12-21T03:15:54.741435Z",
               "yes_price_dollars": "0.0700", "count_fp": "334.00",
               "taker_outcome_side": "yes", "taker_side": "no", "is_block_trade": False}
        t = kp.parse_trade(raw)
        self.assertEqual(t["taker_side"], "yes")
        self.assertAlmostEqual(t["yes_price"], 0.07)
        self.assertEqual(rt.firehose_line(t).split(",")[2], "70")

    def test_parse_time_nanoseconds(self):
        dt = kp.parse_time("2026-12-20T10:00:50.924129123Z")
        self.assertEqual(dt.year, 2026)


class ClientTests(unittest.TestCase):
    def test_paginate_stops_on_empty_and_repeated_cursor(self):
        pages = [{"markets": [{"t": 1}], "cursor": "a"}, {"markets": [{"t": 2}], "cursor": "a"},
                 {"markets": [{"t": 3}], "cursor": ""}]
        calls = []

        def opener(req, timeout):
            calls.append(req.full_url)
            return FakeResponse(pages[len(calls) - 1])

        c = kp.PublicClient(opener=opener, sleep=lambda s: None, min_interval=0)
        items = list(c.paginate("/markets", "markets"))
        self.assertEqual([i["t"] for i in items], [1, 2])   # stopped on repeated cursor
        self.assertIn("cursor=a", calls[1])

    def test_429_backs_off_then_succeeds(self):
        n = {"i": 0}
        slept = []

        def opener(req, timeout):
            n["i"] += 1
            if n["i"] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "too many", {}, io.BytesIO(b"{}"))
            return FakeResponse({"ok": True})

        c = kp.PublicClient(opener=opener, sleep=slept.append, min_interval=0)
        self.assertEqual(c.get("/x"), {"ok": True})
        self.assertTrue(slept and slept[0] >= 1.0)

    def test_pacing_waits_when_bucket_short(self):
        c = kp.PublicClient(min_interval=0)
        import time as _t
        c._pace({"X-RateLimit-Remaining": "50", "X-RateLimit-Cost": "100",
                 "X-RateLimit-Reset": "2.75", "X-RateLimit-Limit": "600"})
        wait = c._next_ok - _t.monotonic()
        self.assertAlmostEqual(wait, 2.75 * 50 / 550, delta=0.05)

    def test_404_raises_typed_error(self):
        def opener(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b"{}"))
        c = kp.PublicClient(opener=opener, sleep=lambda s: None)
        with self.assertRaises(kp.KalshiHTTPError) as cm:
            c.get("/markets/NOPE")
        self.assertEqual(cm.exception.status, 404)


class StoreAndOverroundTests(unittest.TestCase):
    def setUp(self):
        self.db = str(Path(tempfile.mkdtemp()) / "k.sqlite")
        self.con = ks.connect(self.db)

    def test_upserts_are_idempotent(self):
        ms = fsm.demo_markets()
        for m in ms:
            m["open_time"] = "2026-12-18T15:00:00Z"
        ks.upsert_markets(self.con, ms, "live")
        ks.upsert_markets(self.con, ms, "live")
        s = ks.summary(self.con)
        self.assertEqual(s["markets"], 6)
        self.assertEqual(s["result_mismatches"], 0)
        t = {"trade_id": "a", "ticker": "X", "ts": 1.0, "yes_price": 0.1, "count": 2.0,
             "taker_side": "yes", "is_block": False}
        self.assertEqual(ks.upsert_trades(self.con, [t, t]), 1)

    def test_candles_both_schemas(self):
        live = {"end_period_ts": 100, "yes_bid": {"close_dollars": "0.10"},
                "yes_ask": {"close_dollars": "0.12"}, "price": {}, "volume_fp": "5.00"}
        hist = {"end_period_ts": 200, "yes_bid": {"close": "0.20"}, "yes_ask": {"close": "0.22"},
                "price": {}, "volume": "7.00"}
        ks.upsert_candles(self.con, "T", 60, [live, hist])
        rows = self.con.execute("SELECT end_ts, yes_bid_close, volume FROM candles ORDER BY end_ts").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(100, 0.10, 5.0), (200, 0.20, 7.0)])

    def test_overround_asof_join_never_uses_future_candle(self):
        ms = fsm.demo_markets()
        for m in ms:
            m["open_time"] = "2026-12-18T15:00:00Z"
        ks.upsert_markets(self.con, ms, "live")
        # every bracket quotes 0.10/0.12 at t=1000; one bracket jumps at t=5000
        for m in ms:
            ks.upsert_candles(self.con, m["ticker"], 60, [
                {"end_period_ts": 1000, "yes_bid": {"close_dollars": "0.10"},
                 "yes_ask": {"close_dollars": "0.12"}, "price": {}}])
        ks.upsert_candles(self.con, ms[0]["ticker"], 60, [
            {"end_period_ts": 5000, "yes_bid": {"close_dollars": "0.50"},
             "yes_ask": {"close_dollars": "0.52"}, "price": {}}])
        rows = eo.event_series(self.con, "KXHIGHNY-26DEC19", 60, 60)
        at_4600 = [r for r in rows if r["ts"] == 4600][0]
        self.assertAlmostEqual(at_4600["sum_bid"], 0.60)          # 6 x 0.10, jump not yet visible
        at_8200 = [r for r in rows if r["ts"] == 8200][0]
        self.assertAlmostEqual(at_8200["sum_bid"], 1.00)

    def test_sums_handle_empty_sides(self):
        s = eo.sums([(None, 0.02), (0.30, None), (0.5, 0.52)])
        self.assertEqual((s["n_no_bid"], s["n_no_ask"]), (1, 1))
        self.assertAlmostEqual(s["sum_ask"], 0.02 + 1.0 + 0.52)
        self.assertAlmostEqual(s["sum_bid"], 0.0 + 0.30 + 0.5)


class RecorderTests(unittest.TestCase):
    def test_dedupe_and_firehose_roundtrip(self):
        d = rt.Dedupe(size=2)
        self.assertTrue(d.new("a"))
        self.assertFalse(d.new("a"))
        out = tempfile.mkdtemp()
        trades = [{"trade_id": "1", "ticker": "KXHIGHNY-26DEC21-B44.5", "ts": 1797822954.7415,
                   "yes_price": 0.07, "count": 334.0, "taker_side": "yes", "is_block": False}]
        rt.write_firehose(out, trades)
        rt.write_firehose(out, trades)          # second gzip member appends
        f = list(Path(out).glob("firehose_*.csv.gz"))[0]
        lines = gzip.open(f, "rt").read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "1797822954742,KXHIGHNY-26DEC21-B44.5,70,334.00,yes")

    def test_keep_prefixes(self):
        self.assertTrue(rt.keep("KXHIGHNY-1", ["KXHIGH"]))
        self.assertFalse(rt.keep("KXBTC-1", ["KXHIGH"]))
        self.assertTrue(rt.keep("anything", None))


class CandleChunkTests(unittest.TestCase):
    def test_chunks_respect_5000_period_limit(self):
        start, end = 0, 10 * 86400
        ch = fc.chunks(start, end, 1)
        self.assertEqual(ch[0][0], 0)
        self.assertEqual(ch[-1][1], end)
        for s, e in ch:
            self.assertLessEqual((e - s) / 60, 5000)
        for (s0, e0), (s1, e1) in zip(ch, ch[1:]):
            self.assertEqual(s1, e0 + 1)


if __name__ == "__main__":
    unittest.main()
