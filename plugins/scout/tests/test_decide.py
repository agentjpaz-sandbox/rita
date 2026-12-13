"""The decision: pre-emption, layer order, strategies, the script gate, fan-out, failing open."""
import unittest

from _root import ROOT  # noqa: F401
from scout_router import Sources, decide, load_config
from scout_router.decide import split

CFG = load_config()
GOOD_FAST = [{"task_class": "general", "route": "fast", "grade": 0.95, "usd": 0.01}] * 5
GOOD_DEEP_BUILD = [{"task_class": "build", "route": "deep", "grade": 0.95, "usd": 0.01}] * 5
EP_FAST = {"subagents": [{"model": "small"}], "tools": {}}
EP_MID = {"subagents": [{"model": "medium"}], "tools": {}}


def boom(*a, **k):
    raise RuntimeError("layer down")


class PreemptionTest(unittest.TestCase):
    def test_safety_class_preempts_every_layer(self):
        d = decide("define what a secret is", CFG, sources=Sources(runs=GOOD_FAST))
        self.assertEqual((d["route"], d["confidence"], d["layer"]), ("deep", 0.9, "rule"))
        self.assertEqual(d["classes"][0], "safety")

    def test_write_marker_preempts_without_a_safety_class(self):
        d = decide("run x UPDATE orders SET paid = 1", CFG)
        self.assertEqual((d["route"], d["confidence"], d["layer"]), ("deep", 0.9, "rule"))
        self.assertNotIn("safety", d["classes"])

    def test_incident_and_design_preempt_as_class(self):
        d = decide("there is an outage in checkout", CFG, sources=Sources(runs=GOOD_FAST))
        self.assertEqual((d["route"], d["confidence"], d["layer"]), ("deep", 0.75, "class"))
        self.assertIn("incident", d["reason"])
        d = decide("define the architecture", CFG)        # a rule would say script:lookup
        self.assertEqual((d["route"], d["layer"]), ("deep", "class"))
        self.assertIn("design", d["reason"])

    def test_seeded_red_without_preemption_tables_the_rule_wins(self):
        raw = dict(CFG.raw)
        raw["classes"] = {**raw["classes"], "preempt_deep": [], "preempt_judgment": []}
        raw["policy"] = {**raw["policy"], "write_markers": []}
        from scout_router.config import RouterConfig
        d = decide("define what a secret is", RouterConfig(raw))
        self.assertEqual((d["route"], d["layer"]), ("script:lookup", "rule"))


class LayerOrderTest(unittest.TestCase):
    """layered = rule, proven, knn, class. The documents that say otherwise are wrong."""

    def test_rule_beats_proven_and_knn(self):
        src = Sources(runs=GOOD_DEEP_BUILD, search=lambda t, k: [(EP_FAST, 0.9)])
        d = decide("implement the parser", CFG, sources=src)
        self.assertEqual((d["route"], d["layer"]), ("balanced", "rule"))

    def test_proven_beats_knn_and_class(self):
        src = Sources(runs=GOOD_DEEP_BUILD, search=lambda t, k: [(EP_FAST, 0.9)])
        d = decide("build the thing", CFG, sources=src)       # class build, no rule keyword
        self.assertEqual((d["route"], d["layer"], d["confidence"]), ("deep", "proven", 0.95))

    def test_knn_beats_class(self):
        d = decide("build the thing", CFG, sources=Sources(search=lambda t, k: [(EP_FAST, 0.9)]))
        self.assertEqual((d["route"], d["layer"], d["confidence"]), ("fast", "knn", 1.0))
        self.assertEqual(d["alternatives"], [{"route": "fast", "score": 0.9}])

    def test_class_then_default(self):
        d = decide("build the thing", CFG)
        self.assertEqual((d["route"], d["layer"], d["confidence"]), ("balanced", "class", 0.5))
        d = decide("hello there friend", CFG)
        self.assertEqual((d["route"], d["layer"], d["confidence"], d["classes"]), ("balanced", "default", 0.4, ["general"]))

    def test_knn_below_share_is_rejected_but_fills_alternatives(self):
        hits = [(EP_FAST, 0.6), (EP_MID, 0.6), ({"subagents": [], "tools": {"Edit": 9}}, 0.6)]
        d = decide("build the thing", CFG, sources=Sources(search=lambda t, k: hits))
        self.assertEqual(d["layer"], "class")                 # a third of the vote is under 0.45
        self.assertEqual({a["route"] for a in d["alternatives"]}, {"fast", "balanced", "deep"})

    def test_proven_runs_may_be_a_callable(self):
        d = decide("build the thing", CFG, sources=Sources(runs=lambda: GOOD_DEEP_BUILD))
        self.assertEqual(d["layer"], "proven")


class StrategyTest(unittest.TestCase):
    def test_single_layer_strategies_fall_to_the_default(self):
        self.assertEqual(decide("build the thing", CFG, strategy="rules")["layer"], "default")
        self.assertEqual(decide("implement it", CFG, strategy="rules")["layer"], "rule")
        self.assertEqual(decide("implement it", CFG, strategy="knn")["layer"], "default")
        self.assertEqual(decide("implement it", CFG, strategy="proven")["layer"], "default")
        self.assertEqual(decide("implement it", CFG, strategy="proven", sources=Sources(runs=GOOD_DEEP_BUILD))["layer"], "proven")

    def test_llm_only_under_its_own_strategy(self):
        src = Sources(ask=lambda p: '{"route": "fast", "why": "easy"}')
        self.assertEqual(decide("hello there friend", CFG, sources=src)["layer"], "default")
        d = decide("hello there friend", CFG, strategy="llm", sources=src)
        self.assertEqual((d["route"], d["layer"], d["confidence"]), ("fast", "llm", 0.7))

    def test_unknown_strategy_means_layered(self):
        d = decide("build the thing", CFG, strategy="telepathy")
        self.assertEqual((d["layer"], d["strategy"]), ("class", "telepathy"))

    def test_strategy_defaults_to_the_tables(self):
        self.assertEqual(decide("x y z w", CFG)["strategy"], "layered")
        self.assertEqual(decide("build the thing", load_config(overrides={"strategy": "rules"}))["layer"], "default")

    def test_preemption_applies_under_every_strategy(self):
        self.assertEqual(decide("rotate the key", CFG, strategy="knn")["layer"], "rule")


class ScriptGateTest(unittest.TestCase):
    def test_short_question_gets_the_script(self):
        d = decide("define partner key", CFG)
        self.assertEqual((d["route"], d["layer"], d["model"]), ("script:lookup", "rule", None))

    def test_long_task_does_not(self):
        task = "define " + " ".join(["word"] * 25)
        d = decide(task, CFG)
        # The gate is on the rule layer only. The class layer (lookup -> script:lookup) is not gated,
        # as in the source, so a long lookup still ends on the script route, one layer later.
        self.assertEqual((d["route"], d["layer"], d["confidence"]), ("script:lookup", "class", 0.5))
        long_rule_only = "lookup " + " ".join(["word"] * 25)      # a rule keyword that is in no class
        self.assertEqual(decide(long_rule_only, CFG)["layer"], "default")
        self.assertEqual(decide("define " + " ".join(["word"] * 24), CFG)["layer"], "rule")   # 25 words is still short

    def test_the_gate_applies_only_to_script_routes(self):
        d = decide("implement " + " ".join(["word"] * 40), CFG)
        self.assertEqual((d["route"], d["layer"]), ("balanced", "rule"))

    def test_a_list_task_does_not_get_a_script(self):
        d = decide("define these:\n- alpha\n- beta", CFG)
        self.assertNotEqual((d["route"], d["layer"]), ("script:lookup", "rule"))


class FanOutTest(unittest.TestCase):
    def test_split(self):
        self.assertEqual(split("do:\n- one\n* two\n3. three\n4) four"), ["one", "two", "three", "four"])
        self.assertIsNone(split("just\n- one item"))
        self.assertIsNone(split("no list at all"))

    def test_each_item_is_routed(self):
        d = decide("please:\n- implement the parser\n- list all branches\n- say hello nicely", CFG)
        self.assertEqual(d["parallel"], [{"task": "implement the parser", "route": "balanced"},
                                         {"task": "list all branches", "route": "fast"},
                                         {"task": "say hello nicely", "route": "balanced"}])

    def test_capped_at_max_workers(self):
        task = "sweep:\n" + "\n".join(f"- item {i}" for i in range(9))
        self.assertEqual(len(decide(task, CFG)["parallel"]), 6)
        self.assertEqual(len(decide(task, load_config(overrides={"thresholds": {"max_workers": 2}}))["parallel"]), 2)

    def test_no_list_no_plan(self):
        self.assertIsNone(decide("implement the parser", CFG)["parallel"])


class FailOpenTest(unittest.TestCase):
    def test_a_broken_layer_is_skipped_and_named(self):
        d = decide("build the thing", CFG, sources=Sources(search=boom, runs=boom))
        self.assertEqual((d["route"], d["layer"]), ("balanced", "class"))
        self.assertEqual(d["errors"], ["proven: RuntimeError", "knn: RuntimeError"])

    def test_broken_llm_falls_to_default(self):
        d = decide("hello there friend", CFG, strategy="llm", sources=Sources(ask=boom))
        self.assertEqual((d["layer"], d["errors"]), ("default", ["llm: RuntimeError"]))

    def test_no_sources_at_all_never_raises(self):
        for task in ("", "x", "build", "what is it", "list all\n- a\n- b"):
            d = decide(task, CFG)
            self.assertIn(d["route"], CFG.routes)
            self.assertEqual(d["errors"], [])

    def test_decision_is_timed(self):
        d = decide("build the thing", CFG)
        self.assertIsInstance(d["ms"], float)
        self.assertGreaterEqual(d["ms"], 0.0)
        self.assertLess(d["ms"], 50.0)


if __name__ == "__main__":
    unittest.main()
