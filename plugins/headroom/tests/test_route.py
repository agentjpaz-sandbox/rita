import unittest

import helpers as h
from headroom import admit as adm
from headroom import availability as av
from headroom import route as rt

NOW = h.NOW
CFG = h.config()


def pools(**over):
    out = {
        "plan-a": h.state("plan-a", "plan"),
        "sub-b": h.state("sub-b", "subscription"),
        "local-c": h.state("local-c", "self_hosted"),
    }
    out.update(over)
    return {k: v for k, v in out.items() if v is not None}


def go(kind="build", p=None, cfg=CFG, override=None, **kw):
    kw.setdefault("admission", None)
    kw.setdefault("costs", None)
    kw.setdefault("availability", None)
    return rt.route(kind, pools() if p is None else p, cfg, override, now=NOW, **kw)


def limited(engine, until=NOW + 600, canary_due=False):
    return av.Status(engine, "limited", until, NOW + 60, "usage_limit", "probe", canary_due)


class TwoInputs(unittest.TestCase):
    """The latch and the capacity reading are separate inputs. One test per direction."""

    def test_no_latch_and_a_fresh_reading_admits(self):
        d = go()
        self.assertEqual((d.pool, d.model, d.reason, d.admitted), ("plan-a", "balanced", "admit", True))

    def test_no_latch_is_not_headroom(self):
        # Every engine is "up" (no latch record at all) and no pool has a reading: nothing routes.
        d = go(p={}, availability={})
        self.assertTrue(d.denied)
        self.assertEqual([why for _, why in d.skipped], ["no reading"] * 3)

    def test_unlatched_engine_with_a_stale_reading_is_skipped(self):
        d = go(p=pools(**{"plan-a": h.state("plan-a", "plan", fresh=False)}), availability={"plan-a": av.Status("plan-a")})
        self.assertEqual(d.pool, "sub-b")
        self.assertEqual(d.skipped, [("plan-a/balanced", "stale")])

    def test_room_does_not_override_a_latch(self):
        d = go(availability={"plan-a": limited("plan-a")})
        self.assertEqual(d.pool, "sub-b")
        self.assertIn("latched: limited", d.skipped[0][1])

    def test_a_corrupt_latch_cannot_park_an_engine_and_cannot_grant_room(self):
        warned = {"plan-a": av.Status("plan-a", warning="latch for 'plan-a' malformed: treated as not latched")}
        d = go(availability=warned)
        self.assertEqual(d.pool, "plan-a")
        self.assertEqual(len(d.warnings), 1)
        d = go(p=pools(**{"plan-a": None}), availability=warned)
        self.assertEqual(d.pool, "sub-b")
        self.assertEqual(d.skipped[0], ("plan-a/balanced", "no reading"))


class Selection(unittest.TestCase):
    def test_unknown_kind_falls_to_default_or_raises(self):
        self.assertEqual(go("mystery").kind, "default")
        cfg = h.config(task_kinds={"build": CFG["task_kinds"]["build"]})
        with self.assertRaises(ValueError):
            go("mystery", cfg=cfg)

    def test_empty_catalog_raises(self):
        for bad in ({}, {"task_kinds": {}}, {"task_kinds": {"build": []}}, {"task_kinds": {"build": [{"pool": "a"}]}},
                    h.config(pools={"x": {"kind": "made-up"}}), h.config(last_resort={"build": {"pool": ""}})):
            with self.assertRaises(ValueError):
                rt.validate_config(bad)
        rt.validate_config(CFG)
        with self.assertRaises(ValueError):
            go(cfg={"task_kinds": {"build": []}})

    def test_all_skipped_denies_with_reasons_and_earliest_recovery(self):
        p = pools(**{"plan-a": h.state("plan-a", "plan", used=1.0, reset=900.0), "local-c": h.state("local-c", "self_hosted", reachable=False)})
        d = go(p=p, availability={"sub-b": limited("sub-b", until=NOW + 300)})
        self.assertTrue(d.denied)
        self.assertEqual(d.reason, "deny: every candidate skipped")
        self.assertEqual(len(d.skipped), 3)
        self.assertEqual(d.earliest_recovery, NOW + 300)

    def test_last_resort_is_labelled_and_not_an_admission(self):
        cfg = h.config(last_resort={"build": {"pool": "local-c", "model": "local"}, "default": "deny"})
        d = go(p={}, cfg=cfg)
        self.assertEqual((d.pool, d.admitted), ("local-c", False))
        self.assertTrue(d.reason.startswith("last_resort"))
        self.assertTrue(go("default", p={}, cfg=cfg).denied)

    def test_degraded_is_tried_last_but_stays_eligible(self):
        deg = {"plan-a": av.Status("plan-a", "degraded", NOW + 900, NOW + 900, "timeout_burst")}
        self.assertEqual(go(availability=deg).pool, "sub-b")
        only = pools(**{"sub-b": None, "local-c": None})
        d = go(p=only, availability=deg)
        self.assertEqual(d.pool, "plan-a")
        self.assertIn("degraded:timeout_burst", d.reason)

    def test_canary_only_when_the_caller_claimed_it(self):
        lim = {"plan-a": limited("plan-a", canary_due=True)}
        d = go(availability=lim)
        self.assertEqual(d.pool, "sub-b")
        self.assertIn("canary due", d.skipped[0][1])
        d = go(availability=lim, canary_engines=["plan-a"])
        self.assertEqual((d.pool, d.canary), ("plan-a", True))
        # A claimed canary still needs a capacity reading.
        self.assertEqual(go(p=pools(**{"plan-a": None}), availability=lim, canary_engines=["plan-a"]).pool, "sub-b")

    def test_engine_id_comes_from_the_pool_config(self):
        cfg = h.config(pools=dict(CFG["pools"], **{"plan-a": {"kind": "plan", "engine": "vendor-x"}}))
        self.assertEqual(rt.engines(cfg), ["vendor-x", "sub-b", "local-c"])
        self.assertEqual(go(cfg=cfg, availability={"vendor-x": limited("vendor-x")}).pool, "sub-b")

    def test_cost_reorders_only_within_a_capability_tier(self):
        cfg = h.config(task_kinds={"build": [
            {"pool": "plan-a", "model": "balanced", "min_capability": "hard"},
            {"pool": "sub-b", "model": "deep", "min_capability": "hard"},
            {"pool": "local-c", "model": "local", "min_capability": "trivial"},
        ]})
        costs = {"plan-a/balanced": 5.0, "sub-b/deep": 2.0, "local-c/local": 0.0}
        self.assertEqual(go(cfg=cfg, costs=costs).pool, "sub-b")  # cheaper within "hard"; free lower tier does not jump
        self.assertEqual(go(cfg=cfg).pool, "plan-a")

    def test_admission_slots_skip_a_full_pool(self):
        full = {"plan-a": adm.PoolAdmission(False, 1, in_flight_weight=1.0)}
        d = go(admission=full)
        self.assertEqual(d.skipped, [("plan-a/balanced", "over slots 1")])


class Overrides(unittest.TestCase):
    def test_prefer_reorders_but_still_needs_admission(self):
        o = rt.Override("prefer", "sub-b", "deep", "request")
        d = go(override=o)
        self.assertEqual((d.pool, d.reason), ("sub-b", "admit prefer:request"))
        d = go(override=o, p=pools(**{"sub-b": None}))
        self.assertEqual(d.pool, "plan-a")

    def test_pin_bypasses_admission_and_says_so(self):
        o = rt.Override("pin", "sub-b", "deep", "operator")
        d = go(override=o, p={}, availability={"sub-b": limited("sub-b")})
        self.assertEqual((d.pool, d.pinned, d.admitted, d.reason), ("sub-b", True, False, "pin:operator"))
        self.assertEqual(len(d.warnings), 2)

    def test_a_request_may_not_pin(self):
        chosen, notes = rt.resolve_overrides([rt.Override("pin", "sub-b", "deep", "request")])
        self.assertEqual(chosen.kind, "prefer")
        self.assertIn("demoted", notes[0])
        with self.assertRaises(ValueError):
            go(override=rt.Override("pin", "sub-b", "deep", "request"))

    def test_precedence_operator_profile_request(self):
        req = rt.Override("prefer", "local-c", "local", "request")
        prof = rt.Override("pin", "sub-b", "deep", "profile")
        op = rt.Override("prefer", "plan-a", "balanced", "operator")
        self.assertIs(rt.resolve_overrides([req, prof, op])[0], op)
        self.assertIs(rt.resolve_overrides([req, None, prof])[0], prof)
        self.assertEqual(rt.resolve_overrides([]), (None, []))
        with self.assertRaises(ValueError):
            rt.Override("pin", "a", "b", "repo")


if __name__ == "__main__":
    unittest.main()
