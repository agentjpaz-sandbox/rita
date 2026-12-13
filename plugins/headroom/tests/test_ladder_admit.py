import unittest

import helpers as h
from headroom import admit as adm
from headroom import ladder

BACK = {"max_used_pct": 50.0, "band": "normal", "severity_normal": True}
REQ = {"session_id": "s1", "session_class": "standard", "in_flight_weight": 0.0, "weight": 1.0}


class Ladder(unittest.TestCase):
    def test_window_at_100_beats_an_override(self):
        d = ladder.admit(REQ, None, dict(BACK, max_used_pct=100.0), 5, 2)
        self.assertEqual((d["action"], d["source"]), ("deny", "backstop"))

    def test_nan_usage_is_not_room(self):
        self.assertEqual(ladder.admit(REQ, None, dict(BACK, max_used_pct=float("nan")), None, 2)["action"], "deny")

    def test_missing_backstop_input_is_a_caller_bug(self):
        with self.assertRaises(KeyError):
            ladder.admit(REQ, None, {"max_used_pct": 1.0, "band": "normal"}, None, 2)

    def test_override_limit(self):
        self.assertEqual(ladder.admit(REQ, None, BACK, 1, 2)["action"], "admit")
        self.assertEqual(ladder.admit(dict(REQ, in_flight_weight=1.0), None, BACK, 1, 2)["action"], "deny")

    def test_backstops_stop_sheddable_first(self):
        shed = dict(REQ, session_class="sheddable")
        self.assertEqual(ladder.admit(shed, None, dict(BACK, band="exhausted"), None, 2)["action"], "deny")
        self.assertEqual(ladder.admit(REQ, None, dict(BACK, band="exhausted"), None, 2)["action"], "admit")
        raised = dict(BACK, severity_normal=False, max_used_pct=97.0)
        self.assertEqual(ladder.admit(REQ, None, raised, None, 2)["action"], "deny")
        self.assertEqual(ladder.admit(dict(REQ, session_class="critical"), None, raised, None, 2)["action"], "admit")

    def test_static_default_slots(self):
        self.assertEqual(ladder.admit(REQ, None, BACK, None, 2)["source"], "default")
        self.assertEqual(ladder.admit(dict(REQ, in_flight_weight=2.0), None, BACK, None, 2)["action"], "deny")

    def test_allowance_entry(self):
        allow = {"rung": 2, "levels": {"sessions": {"s1": {"paid_slots": 1, "defer": ["sheddable"], "route_class": "offload"}}}}
        self.assertEqual(ladder.admit(REQ, allow, BACK, None, 2)["action"], "admit")
        self.assertEqual(ladder.admit(dict(REQ, session_class="sheddable"), allow, BACK, None, 2)["action"], "defer")
        over = dict(REQ, in_flight_weight=1.0)
        self.assertEqual(ladder.admit(over, allow, BACK, None, 2)["action"], "deny")
        self.assertEqual(ladder.admit(dict(over, offload_ok=True, offload_headroom="free"), allow, BACK, None, 2)["action"], "offload")
        self.assertEqual(ladder.admit(dict(over, offload_ok=True, offload_headroom="unknown"), allow, BACK, None, 2)["action"], "defer")


class Admit(unittest.TestCase):
    def test_no_reading_is_a_deny(self):
        self.assertEqual(adm.admit(None, 0.0, None), (False, "no reading"))

    def test_unreachable_and_stale_are_denies(self):
        self.assertEqual(adm.admit(h.state(reachable=False), 0.0, None)[0], False)
        self.assertEqual(adm.admit(h.state(fresh=False), 0.0, None), (False, "stale"))

    def test_non_finite_usage_is_a_deny_not_an_admit(self):
        # Seeded red: NaN compares False against every threshold, so without the explicit check
        # `used + cost >= 0.995` is False and the pool would be admitted.
        for bad in (float("nan"), float("inf")):
            ok, why = adm.admit(h.state(used=bad), 0.0, None)
            self.assertFalse(ok, bad)
            self.assertIn("unreadable", why)
        self.assertFalse(float("nan") + 0.0 >= adm.EXHAUST_USED)  # the trap the check closes

    def test_exhausted_counts_the_task_cost(self):
        self.assertEqual(adm.admit(h.state(used=0.99), 0.01, None), (False, "exhausted"))
        self.assertEqual(adm.admit(h.state(used=0.98), 0.01, None), (True, "headroom"))

    def test_self_hosted_is_not_gated_on_used_frac(self):
        self.assertTrue(adm.admit(h.state(kind="self_hosted", used=1.0), 0.0, None)[0])

    def test_slots_and_operator_limit(self):
        ctx = adm.PoolAdmission(controlled=False, slots=3, in_flight_weight=1.0, operator_limit=1)
        self.assertEqual(adm.admit(h.state(), 0.0, ctx), (False, "over slots 1"))
        self.assertTrue(adm.admit(h.state(), 0.0, adm.PoolAdmission(controlled=False, slots=3, in_flight_weight=1.0))[0])

    def test_controlled_pool_goes_through_the_ladder_and_says_what_was_missing(self):
        ok, why = adm.admit(h.state(kind="subscription"), 0.0, adm.PoolAdmission(controlled=True, slots=None))
        self.assertTrue(ok)
        self.assertIn("slots not configured", why)
        self.assertIn("no controller allowance", why)
        ok, why = adm.admit(h.state(kind="subscription", used=1.0), 0.0, adm.PoolAdmission(controlled=True, slots=2))
        self.assertFalse(ok)
        self.assertTrue(why.startswith("ladder deny"))

    def test_operator_limit_caps_an_allowance(self):
        allow = {"levels": {"sessions": {"s1": {"paid_slots": 5}}}}
        ctx = adm.PoolAdmission(True, 5, allow, "s1", in_flight_weight=1.0, operator_limit=1)
        self.assertFalse(adm.admit(h.state(kind="subscription"), 0.0, ctx)[0])


if __name__ == "__main__":
    unittest.main()
