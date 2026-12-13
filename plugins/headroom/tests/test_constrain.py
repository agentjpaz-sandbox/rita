"""Headroom behind another router: a capacity constraint on that router's decision, never a
second opinion on where the task belongs."""
import unittest
from unittest import mock

import helpers as h
from headroom import constrain as cn

NOW = h.NOW

# The upstream router chose `balanced` (plan-a for a build) and offered deep, then local.
UP = {"v": 1, "route": "balanced", "kind": "build", "owner": "builder", "reason": "rule: short prompt",
      "confidence": 0.75, "layer": "rule", "alternatives": ["deep", "local"], "policy": ["no-prod-writes"], "ms": 1}


def decide(docs=None, cfg=None, up=None, svc=None):
    svc = svc or h.service(cfg=cfg, docs=docs)
    adj, row = svc.decide(session="s1", upstream=dict(UP if up is None else up))
    return adj, row, svc


class Constrain(unittest.TestCase):
    def test_capacity_is_fine_so_the_route_is_kept(self):
        adj, row, _ = decide()
        self.assertEqual((adj.route, adj.pool, adj.admitted, adj.adjusted), ("balanced", "plan-a", True, False))
        self.assertEqual(adj.reason, "kept balanced: plan-a has headroom")
        self.assertEqual((row["model"], row["upstream_route"], row["adjusted"], row["kind"]), ("balanced", "balanced", False, "build"))

    def test_the_first_route_is_full_so_it_moves_to_the_first_alternative_with_capacity(self):
        docs = h.all_docs()
        docs["plan-a"] = h.plan_doc(percent=100.0)
        adj, _, _ = decide(docs)
        self.assertEqual((adj.route, adj.pool, adj.admitted, adj.adjusted), ("deep", "sub-b", True, True))
        self.assertIn("moved balanced -> deep: plan-a/balanced: exhausted", adj.reason)

    def test_alternatives_are_tried_in_the_upstream_order_not_the_catalog_order(self):
        docs = h.all_docs()
        docs["plan-a"] = h.plan_doc(percent=100.0)
        adj, _, _ = decide(docs, up=dict(UP, alternatives=["local", "deep"]))
        self.assertEqual((adj.route, adj.pool), ("local", "local-c"))

    def test_a_latched_engine_is_full_although_its_reading_has_room(self):
        svc = h.service()
        svc.registry.set("plan-a", "limited", "usage_limit", "operator", until=NOW + 600)
        adj, _, _ = decide(svc=svc)
        self.assertEqual(adj.route, "deep")
        self.assertIn("latched: limited", adj.reason)

    def test_it_never_leaves_the_routes_the_upstream_router_offered(self):
        # local-c has room, but the upstream router did not offer `local`: it is not a choice.
        docs = {"local-c": h.hosted_doc()}
        adj, _, _ = decide(docs, up=dict(UP, alternatives=["deep"]))
        self.assertIn(adj.route, ("balanced", "deep"))
        self.assertFalse(adj.admitted)

    def test_stale_capacity_data_takes_the_most_conservative_allowed_route_and_says_why(self):
        docs = {"plan-a": h.plan_doc(age=7200.0), "sub-b": h.window_doc(age=7200.0), "local-c": h.hosted_doc(age=7200.0)}
        adj, row, _ = decide(docs)
        self.assertEqual((adj.route, adj.pool, adj.admitted, adj.adjusted), ("local", "", False, True))
        self.assertIn("no capacity shown for balanced (plan-a/balanced: stale", adj.reason)
        self.assertIn("most conservative allowed route local, not admitted", adj.reason)
        self.assertIs(row["admitted"], False)

    def test_missing_capacity_data_is_the_same_as_stale(self):
        adj, _, _ = decide({})
        self.assertEqual((adj.route, adj.admitted), ("local", False))
        self.assertIn("unreachable", adj.reason)

    def test_the_conservative_order_is_configuration(self):
        adj, _, _ = decide({}, cfg=h.config(conservative=["deep", "balanced", "local"]))
        self.assertEqual(adj.route, "deep")

    def test_a_route_known_to_be_full_is_not_the_conservative_choice_while_another_is_only_unknown(self):
        svc = h.service(docs={})
        svc.registry.set("local-c", "limited", "outage", "operator", until=NOW + 600)  # local: known out
        adj, _, _ = decide(svc=svc)
        self.assertEqual((adj.route, adj.admitted), ("balanced", False))

    def test_a_route_no_pool_serves_has_no_reading(self):
        adj, _, _ = decide(up=dict(UP, route="fast", alternatives=["balanced"]))
        self.assertEqual((adj.route, adj.pool), ("balanced", "plan-a"))
        self.assertIn("fast: no reading: no configured pool serves this route", adj.reason)

    def test_with_nothing_configured_there_is_no_capacity_data_so_no_headroom_is_claimed(self):
        adj, row, svc = decide(cfg={})
        self.assertEqual((adj.route, adj.admitted, row["error"]), ("local", False, None))
        self.assertIn("no configured pool serves this route", adj.reason)

    def test_a_route_that_is_not_a_model_is_kept_and_is_never_a_destination(self):
        adj, _, _ = decide({}, up=dict(UP, route="script:lookup", alternatives=["deep"]))
        self.assertEqual((adj.route, adj.adjusted, adj.admitted), ("script:lookup", False, False))
        self.assertIn("not a model route", adj.reason)
        adj, _, _ = decide({}, up=dict(UP, alternatives=["script:lookup", "deep"]))
        self.assertEqual(adj.route, "balanced")
        self.assertNotIn("script:lookup", adj.allowed)

    def test_an_upstream_decision_without_a_route_is_a_recorded_failure_not_a_route(self):
        adj, row, svc = decide(up={"v": 1, "kind": "build"})
        self.assertIsNone(adj)
        self.assertIn("names no route", row["error"])
        self.assertTrue(svc.alerts)

    def test_the_record_keeps_kind_owner_and_policy_and_links_the_upstream_decision(self):
        docs = h.all_docs()
        docs["plan-a"] = h.plan_doc(percent=100.0)
        adj, _, _ = decide(docs)
        v1 = cn.to_decision_v1(adj, UP, ms=1.23456)
        self.assertEqual((v1["v"], v1["route"], v1["layer"], v1["ms"]), (1, "deep", "headroom", 1.235))
        self.assertEqual((v1["kind"], v1["owner"], v1["policy"], v1["confidence"]), ("build", "builder", ["no-prod-writes"], 0.75))
        self.assertEqual(v1["alternatives"], ["balanced", "local"])
        self.assertEqual(v1["upstream"], {"route": "balanced", "layer": "rule", "reason": "rule: short prompt"})
        self.assertTrue(v1["adjusted"] and v1["admitted"])
        self.assertTrue(v1["reason"].startswith("headroom: moved balanced -> deep"))

    def test_overrides_and_canaries_do_not_apply_to_a_constraint(self):
        cfg = h.config(override={"kind": "pin", "pool": "local-c", "model": "local"}, canary_kinds=["build"])
        svc = h.service(cfg=cfg)
        svc.registry.set("plan-a", "limited", "usage_limit", "operator", until=NOW + 600)
        with mock.patch.object(svc.registry, "claim_canary", side_effect=AssertionError("claimed a canary")):
            adj, _, _ = decide(svc=svc)
        self.assertEqual(adj.route, "deep")


class Red(unittest.TestCase):
    """The checks above can fail: break the rule and see the same assertions go red."""

    def test_red_treating_a_stale_reading_as_room_keeps_the_route(self):
        docs = {"plan-a": h.plan_doc(age=7200.0)}
        with mock.patch("headroom.admit.admit", return_value=(True, "headroom")):
            adj, _, _ = decide(docs)
        with self.assertRaises(AssertionError):
            self.assertEqual((adj.route, adj.admitted), ("local", False))

    def test_red_ignoring_the_allowed_set_reaches_a_route_nobody_offered(self):
        docs = {"local-c": h.hosted_doc()}
        with mock.patch("headroom.constrain.allowed_routes", return_value=["balanced", "deep", "local"]):
            adj, _, _ = decide(docs, up=dict(UP, alternatives=["deep"]))
        with self.assertRaises(AssertionError):
            self.assertIn(adj.route, ("balanced", "deep"))


if __name__ == "__main__":
    unittest.main()
