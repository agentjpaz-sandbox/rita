import json
import os
import tempfile
import unittest

import helpers as h
from headroom import engine
from headroom import pools as pl

NOW = h.NOW


class Adapters(unittest.TestCase):
    def test_window_usage_reads_a_good_document(self):
        p = pl.from_window_usage(h.window_doc(percent=40.0), "weekly_all", NOW, 1800, name="w")
        self.assertTrue(p.reachable and p.fresh)
        self.assertAlmostEqual(p.used_frac, 0.4)

    def test_window_usage_missing_data_is_unreachable(self):
        cases = {
            "no window": h.window_doc(windows={}),
            "probe error": h.window_doc(last_error="boom"),
            "no fetch time": h.window_doc(fetched_at=None),
            "percent is a string": {**h.window_doc(), "windows": {"weekly_all": {**h.window_doc()["windows"]["weekly_all"], "percent": "20"}}},
            "percent is NaN": {**h.window_doc(), "windows": {"weekly_all": {**h.window_doc()["windows"]["weekly_all"], "percent": float("nan")}}},
            "no pacing": {**h.window_doc(), "windows": {"weekly_all": {"percent": 1.0, "burn_pct_per_hour": 0.0, "seconds_to_reset": 5.0}}},
        }
        for label, doc in cases.items():
            p = pl.from_window_usage(doc, "weekly_all", NOW, 1800, name="w")
            self.assertFalse(p.reachable, label)
            self.assertEqual(p.used_frac, 1.0, label)

    def test_stale_and_future_readings_are_not_fresh(self):
        self.assertFalse(pl.from_window_usage(h.window_doc(age=1801), "weekly_all", NOW, 1800, name="w").fresh)
        self.assertFalse(pl.from_window_usage(h.window_doc(age=-3600), "weekly_all", NOW, 1800, name="w").fresh)
        self.assertTrue(pl.from_window_usage(h.window_doc(age=1800), "weekly_all", NOW, 1800, name="w").fresh)

    def test_plan_usage_binding_window_and_flags(self):
        p = pl.from_plan_usage(h.plan_doc(percent=30.0), NOW, 1800, name="p")
        self.assertAlmostEqual(p.used_frac, 0.3)
        self.assertAlmostEqual(p.seconds_to_reset, 3600.0)
        self.assertAlmostEqual(p.elapsed_frac, 0.8)
        self.assertEqual(pl.from_plan_usage(h.plan_doc(rate_limit_reached=True), NOW, 1800, name="p").used_frac, 1.0)
        self.assertEqual(pl.from_plan_usage(h.plan_doc(ordinary_usage_allowed=False), NOW, 1800, name="p").used_frac, 1.0)
        self.assertFalse(pl.from_plan_usage(h.plan_doc(stale=True), NOW, 1800, name="p").fresh)
        self.assertFalse(pl.from_plan_usage(h.plan_doc(error="x"), NOW, 1800, name="p").reachable)
        self.assertFalse(pl.from_plan_usage(h.plan_doc(windows={}), NOW, 1800, name="p").reachable)

    def test_burn_from_history(self):
        rising = [(NOW - 3600, 10.0), (NOW - 1800, 15.0), (NOW, 20.0)]
        self.assertAlmostEqual(pl.burn_from_history(rising, NOW), 0.10)
        self.assertEqual(pl.burn_from_history([(NOW - 60, 10.0), (NOW, 50.0)], NOW), 0.0)  # span too short
        reset = [(NOW - 7200, 90.0), (NOW - 3600, 5.0), (NOW, 6.0)]
        self.assertAlmostEqual(pl.burn_from_history(reset, NOW), 0.01)

    def test_api_budget(self):
        doc = {"spent_usd": 25.0, "budget_usd": 100.0, "fetched_at": NOW - 5}
        p = pl.from_api_budget(doc, NOW, 1800, name="b")
        self.assertTrue(p.reachable and p.fresh)
        self.assertAlmostEqual(p.used_frac, 0.25)
        for bad in ({"spent_usd": 1.0}, dict(doc, budget_usd=0), dict(doc, spent_usd="1"), dict(doc, fetched_at=None),
                    dict(doc, period_start=10.0, period_end=5.0)):
            self.assertFalse(pl.from_api_budget(bad, NOW, 1800, name="b").reachable, bad)
        self.assertFalse(pl.from_api_budget(dict(doc, fetched_at=NOW - 4000), NOW, 1800, name="b").fresh)

    def test_month_bounds_wrap_december(self):
        start, end = pl.month_bounds(1798675200.0)  # 2026-12-31T00:00:00Z
        self.assertEqual(end - start, 31 * 86400)

    def test_self_hosted(self):
        self.assertTrue(pl.from_self_hosted(h.hosted_doc(), NOW, 120, name="c").reachable)
        for bad in (h.hosted_doc(healthy=False), h.hosted_doc(depth=8), h.hosted_doc(healthy="yes"),
                    h.hosted_doc(max_queue=0), {"healthy": True}):
            self.assertFalse(pl.from_self_hosted(bad, NOW, 120, name="c").reachable, bad)
        self.assertFalse(pl.from_self_hosted(h.hosted_doc(age=121), NOW, 120, name="c").fresh)

    def test_engine_headroom(self):
        s = {"running": 0, "waiting": 0, "kv_pct": 0.1, "sampled_at": NOW - 1}
        self.assertEqual(engine.headroom_of(s, NOW), "free")
        self.assertEqual(engine.headroom_of(dict(s, running=1), NOW, slots=4), "busy")
        self.assertEqual(engine.headroom_of(dict(s, running=4), NOW, slots=4), "saturated")
        self.assertEqual(engine.headroom_of(dict(s, waiting=1), NOW), "saturated")
        self.assertEqual(engine.headroom_of(dict(s, kv_pct=0.9), NOW), "saturated")
        for unknown in (None, {}, dict(s, sampled_at=NOW - 61), dict(s, sampled_at=NOW + 600), dict(s, running=None),
                        dict(s, waiting="0")):
            self.assertEqual(engine.headroom_of(unknown, NOW), "unknown", unknown)

    def test_engine_gauges_only_free_and_busy_are_room(self):
        s = {"running": 1, "waiting": 0, "sampled_at": NOW - 1}
        self.assertTrue(pl.from_engine_gauges(s, NOW, 60, name="e", slots=4).reachable)
        self.assertFalse(pl.from_engine_gauges(dict(s, waiting=2), NOW, 60, name="e", slots=4).reachable)
        self.assertFalse(pl.from_engine_gauges({}, NOW, 60, name="e").reachable)


class LoadPools(unittest.TestCase):
    SPEC = h.config()["pool_sources"]

    def test_every_pool_read(self):
        pools = pl.load_pools(self.SPEC, NOW, pl.FakeReader(h.all_docs()))
        self.assertTrue(all(p.reachable and p.fresh for p in pools.values()), pools)

    def test_missing_snapshot_is_unreachable_never_headroom(self):
        pools = pl.load_pools(self.SPEC, NOW, pl.FakeReader({}))
        self.assertEqual(set(pools), set(self.SPEC))
        for p in pools.values():
            self.assertFalse(p.reachable)
            self.assertFalse(p.fresh)
            self.assertEqual(p.used_frac, 1.0)

    def test_a_reader_that_raises_is_unreachable_not_a_crash(self):
        docs = dict(h.all_docs(), **{"plan-a": OSError("disk")})
        pools = pl.load_pools(self.SPEC, NOW, pl.FakeReader(docs))
        self.assertFalse(pools["plan-a"].reachable)
        self.assertTrue(pools["sub-b"].reachable)

    def test_wrong_shapes(self):
        spec = {"x": "nope", "y": {"adapter": "made_up"}, "z": {"adapter": "self_hosted"}}
        pools = pl.load_pools(spec, NOW, pl.FakeReader({"y": {}, "z": ["not", "an", "object"]}))
        self.assertTrue(all(not p.reachable for p in pools.values()))
        self.assertEqual(pl.load_pools(None, NOW, pl.FakeReader()), {})

    def test_file_reader(self):
        with tempfile.TemporaryDirectory() as d:
            good, bad, hist = (os.path.join(d, n) for n in ("good.json", "bad.json", "hist.jsonl"))
            with open(good, "w") as f:
                json.dump(h.plan_doc(), f)
            with open(bad, "w") as f:
                f.write("{not json")
            with open(hist, "w") as f:
                f.write(json.dumps({"ts": NOW - 3600, "percent_used": 5.0}) + "\nnot json\n")
                f.write(json.dumps({"ts": NOW, "percent_used": 10.0}) + "\n")
            spec = {
                "g": {"adapter": "plan_usage", "path": good, "history_path": hist},
                "b": {"adapter": "plan_usage", "path": bad},
                "m": {"adapter": "plan_usage", "path": os.path.join(d, "absent.json")},
                "n": {"adapter": "plan_usage"},
            }
            pools = pl.load_pools(spec, NOW, pl.FileReader())
            self.assertTrue(pools["g"].reachable)
            self.assertAlmostEqual(pools["g"].burn_per_h, 0.05)
            for name in "bmn":
                self.assertFalse(pools[name].reachable, name)

    def test_load_admission(self):
        spec = {
            "sub": {"adapter": "window_usage", "slots": 3, "operator_limit": 1},
            "plan": {"adapter": "plan_usage", "allowance_path": "/x"},
            "bare": {"adapter": "plan_usage", "slots": -1},
        }
        out = pl.load_admission(spec, "s1", read_allowance=lambda path: None)
        self.assertTrue(out["sub"].controlled)
        self.assertEqual((out["sub"].slots, out["sub"].operator_limit), (3, 1))
        self.assertTrue(out["plan"].controlled)
        self.assertIsNone(out["plan"].allowance)  # unreadable allowance is None, never guessed
        self.assertFalse(out["bare"].controlled)
        self.assertIsNone(out["bare"].slots)


if __name__ == "__main__":
    unittest.main()
