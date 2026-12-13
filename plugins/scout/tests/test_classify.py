"""Step 0: classes and their precedence, and the data files behind them."""
import os
import tempfile
import unittest

from _root import ROOT  # noqa: F401
from scout_router.classify import classify
from scout_router.config import ConfigError, RouterConfig, load_config

CFG = load_config()


class ClassifyTest(unittest.TestCase):
    def test_each_class(self):
        cases = {
            "incident": "the checkout page is failing since noon",
            "lookup": "what is a partner key",
            "schema": "which column holds the order id",
            "bulk": "list all open branches",
            "build": "implement the retry wrapper",
            "design": "sketch the architecture for the importer",
            "safety": "rotate the signing key",
        }
        for cls, task in cases.items():
            with self.subTest(cls=cls):
                self.assertIn(cls, classify(task, CFG))

    def test_no_match_is_general(self):
        self.assertEqual(classify("hello there friend", CFG), ["general"])

    def test_all_matches_in_precedence_order(self):
        got = classify("Review the schema and list all tables, then fix prod", CFG)
        self.assertEqual(got, ["safety", "design", "bulk", "schema"])
        self.assertEqual(got, sorted(got, key=CFG.precedence.index))

    def test_matching_is_case_insensitive_and_on_word_boundaries(self):
        self.assertEqual(classify("WHAT IS this", CFG), ["lookup"])
        self.assertEqual(classify("the tunnels are open", CFG), ["general"])   # `tunnel`, not `tunnels`
        self.assertEqual(classify("What are these two things", CFG), ["general"])   # only `what is` is a lookup

    def test_seeded_red_class_removed_from_data(self):
        raw = dict(CFG.raw)
        raw["classes"] = {**raw["classes"], "regex": {k: v for k, v in raw["classes"]["regex"].items() if k != "lookup"}}
        self.assertEqual(classify("what is a partner key", RouterConfig(raw)), ["general"])


class ConfigTest(unittest.TestCase):
    def test_shipped_tables(self):
        self.assertEqual(CFG.routes, ["script:lookup", "script:schema", "fast", "balanced", "deep"])
        self.assertEqual(CFG.default, "balanced")
        self.assertEqual(len(CFG.rules), 5)
        self.assertEqual(CFG.thresholds["knn_min_similarity"], 0.55)
        self.assertTrue(CFG.specialists and CFG.refuse and CFG.write_markers)

    def test_overrides_replace_keys_and_merge_thresholds(self):
        c = load_config(overrides={"default": "fast", "strategy": "rules", "thresholds": {"script_max_words": 3},
                                   "rules": [{"when": ["zebra"], "route": "deep"}], "unknown": 1})
        self.assertEqual((c.default, c.strategy, len(c.rules)), ("fast", "rules", 1))
        self.assertEqual(c.threshold("script_max_words", 25), 3)
        self.assertEqual(c.threshold("knn_min_share", 0), 0.45)

    def test_organisation_data_dir_replaces_a_file_and_falls_back_for_the_other(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "specialists.toml"), "w") as f:
                f.write('[[specialist]]\nname = "gardener"\nwhen = ["hedge"]\n')
            c = load_config(d)
            self.assertEqual([s["name"] for s in c.specialists], ["gardener"])
            self.assertEqual(len(c.rules), 5)   # routing.toml came from the shipped example

    def test_bad_tables_are_refused(self):
        raw = dict(CFG.raw)
        with self.assertRaises(ConfigError):
            RouterConfig({**raw, "default": "nowhere"})
        with self.assertRaises(ConfigError):
            RouterConfig({**raw, "rules": [{"when": ["x"], "route": "warp"}]})
        with self.assertRaises(ConfigError):
            RouterConfig({**raw, "classes": {**raw["classes"], "precedence": ["safety"]}})


if __name__ == "__main__":
    unittest.main()
