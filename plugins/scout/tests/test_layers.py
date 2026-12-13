"""Each layer on its own, with fakes for everything it reads."""
import json
import unittest

from _root import ROOT  # noqa: F401
from scout_router import layers
from scout_router.config import load_config

CFG = load_config()


def ep(models=(), tools=None, corrected=False, error=False):
    return {"subagents": json.dumps([{"model": m} for m in models]), "tools": json.dumps(tools or {}),
            "user_correction": 1 if corrected else 0, "had_error": 1 if error else 0}


class RuleLayerTest(unittest.TestCase):
    def test_first_rule_in_file_order_wins_not_the_best_match(self):
        route, reason, conf = layers.rules("define the review design debug rfc", CFG)
        self.assertEqual(route, "script:lookup")       # one hit in rule 1 beats four hits in rule 5
        self.assertIn("define", reason)
        self.assertAlmostEqual(conf, 0.7)

    def test_confidence_grows_with_hits_and_caps_at_three(self):
        self.assertAlmostEqual(layers.rules("review", CFG)[2], 0.7)
        self.assertAlmostEqual(layers.rules("review the rfc", CFG)[2], 0.8)
        self.assertAlmostEqual(layers.rules("design review of the rfc", CFG)[2], 0.9)
        self.assertAlmostEqual(layers.rules("design debug review rfc incident", CFG)[2], 0.9)

    def test_word_boundaries_and_phrases(self):
        self.assertIsNone(layers.rules("the modules are refactored", CFG))   # neither `module` nor `refactor`
        self.assertEqual(layers.rules("find the foreign key", CFG)[0], "script:schema")
        self.assertIsNone(layers.rules("nothing to see", CFG))

    def test_seeded_red_no_rules(self):
        self.assertIsNone(layers.rules("define this", load_config(overrides={"rules": []})))


class ProvenLayerTest(unittest.TestCase):
    def runs(self, route, n, grade, usd=0.0, cls="build"):
        return [{"task_class": cls, "route": route, "grade": grade, "usd": usd} for _ in range(n)]

    def test_needs_min_trials_and_min_grade(self):
        self.assertIsNone(layers.proven(["build"], CFG, self.runs("fast", 4, 1.0)))
        self.assertIsNone(layers.proven(["build"], CFG, self.runs("fast", 5, 0.79)))
        route, reason, conf = layers.proven(["build"], CFG, self.runs("fast", 5, 0.9))
        self.assertEqual(route, "fast")
        self.assertIn("5 graded runs at 90%", reason)
        self.assertAlmostEqual(conf, 0.9)

    def test_confidence_is_capped(self):
        self.assertAlmostEqual(layers.proven(["build"], CFG, self.runs("fast", 6, 1.0))[2], 0.95)

    def test_cost_breaks_ties_between_good_routes(self):
        runs = self.runs("deep", 5, 0.92, usd=1.0) + self.runs("fast", 5, 0.9, usd=0.01)
        self.assertEqual(layers.proven(["build"], CFG, runs)[0], "fast")     # 0.92 - 0.05 < 0.9 - 0.0005
        runs = self.runs("deep", 5, 0.99, usd=1.0) + self.runs("fast", 5, 0.9, usd=0.01)
        self.assertEqual(layers.proven(["build"], CFG, runs)[0], "deep")

    def test_only_graded_runs_of_the_tasks_classes_count(self):
        runs = self.runs("fast", 5, 0.9, cls="bulk") + [{"task_class": "build", "route": "fast", "grade": None, "usd": 0}] * 9
        self.assertIsNone(layers.proven(["build"], CFG, runs))
        self.assertEqual(layers.proven(["build", "bulk"], CFG, runs)[0], "fast")

    def test_no_runs_and_unknown_routes(self):
        self.assertIsNone(layers.proven(["build"], CFG, None))
        self.assertIsNone(layers.proven(["build"], CFG, []))
        self.assertIsNone(layers.proven(["build"], CFG, self.runs("retired-route", 9, 1.0)))


class KnnLayerTest(unittest.TestCase):
    def test_episode_route_labels(self):
        self.assertEqual(layers.episode_route(ep(models=["vendor-small-1"]), CFG), "fast")
        self.assertEqual(layers.episode_route(ep(models=["vendor-medium-1"]), CFG), "balanced")
        self.assertEqual(layers.episode_route(ep(models=["vendor-medium-1", "x-small"]), CFG), "fast")   # table order
        self.assertEqual(layers.episode_route(ep(tools={"Read": 2, "Grep": 1}), CFG), "script:lookup")
        self.assertEqual(layers.episode_route(ep(tools={"Read": 4}), CFG), "deep")            # more than three calls
        self.assertEqual(layers.episode_route(ep(tools={"Read": 1, "Edit": 1}), CFG), "deep")  # not read-only
        self.assertEqual(layers.episode_route({"subagents": None, "tools": None}, CFG), "script:lookup")
        self.assertEqual(layers.episode_route({"subagents": [{"model": "A-SMALL"}], "tools": {}}, CFG), "fast")   # parsed already

    def test_votes_are_weighted_by_similarity_and_outcome(self):
        hits = [(ep(models=["small"]), 0.9), (ep(tools={"Edit": 9}), 0.8), (ep(tools={"Edit": 9}, corrected=True), 0.8)]
        route, reason, share, votes = layers.knn("t", CFG, lambda task, k: hits)
        self.assertAlmostEqual(votes["fast"], 0.9)
        self.assertAlmostEqual(votes["deep"], 0.8 + 0.8 * 0.3)
        self.assertEqual(route, "deep")
        self.assertAlmostEqual(share, 1.04 / 1.94)
        self.assertIn("3 similar past episodes", reason)

    def test_weak_neighbours_do_not_vote(self):
        self.assertIsNone(layers.knn("t", CFG, lambda task, k: [(ep(models=["small"]), 0.54), (None, 0.99)]))
        self.assertEqual(layers.knn("t", CFG, lambda task, k: [(ep(models=["small"]), 0.55)])[0], "fast")

    def test_errored_episode_counts_less(self):
        hits = [(ep(models=["small"], error=True), 0.9), (ep(models=["medium"]), 0.6)]
        self.assertEqual(layers.knn("t", CFG, lambda task, k: hits)[0], "balanced")   # 0.27 against 0.6

    def test_k_comes_from_the_thresholds_and_no_search_is_no_answer(self):
        seen = []
        layers.knn("t", CFG, lambda task, k: seen.append(k) or [])
        self.assertEqual(seen, [15])
        self.assertIsNone(layers.knn("t", CFG, None))
        self.assertIsNone(layers.knn("t", CFG, lambda task, k: []))


class LlmLayerTest(unittest.TestCase):
    def test_valid_reply(self):
        got = layers.llm("t", CFG, lambda p: 'Sure: {"route": "fast", "why": "mechanical"}')
        self.assertEqual(got, ("fast", "classifier: mechanical", 0.7))

    def test_prompt_lists_the_routes_and_the_task(self):
        seen = []
        layers.llm("sort the list", CFG, lambda p: seen.append(p) or "{}")
        self.assertIn("sort the list", seen[0])
        for r in CFG.routes:
            self.assertIn(r, seen[0])

    def test_unknown_route_garbage_and_no_model(self):
        self.assertIsNone(layers.llm("t", CFG, lambda p: '{"route": "warp", "why": "x"}'))
        self.assertIsNone(layers.llm("t", CFG, lambda p: "no json here"))
        self.assertIsNone(layers.llm("t", CFG, lambda p: "{broken"))
        self.assertIsNone(layers.llm("t", CFG, None))


if __name__ == "__main__":
    unittest.main()
