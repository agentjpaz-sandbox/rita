"""The plugin as the core sees it: reply shapes through the SDK, failing open, actions, manifest."""
import importlib.util
import io
import json
import os
import sys
import tomllib
import unittest
from unittest import mock

from _root import ROOT
import rita_sdk as rita

from test_record import check_v1

spec = importlib.util.spec_from_file_location("scout_main", os.path.join(ROOT, "main.py"))
main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(main)

PROMPT = "implement the retry wrapper for the importer"


def prompt(text=PROMPT, config=None):
    return rita.simulate("prompt", {"prompt": text}, config=config)


def quiet(fn):
    with mock.patch.object(sys, "stderr", io.StringIO()) as err:
        return fn(), err.getvalue()


class PromptTest(unittest.TestCase):
    def test_route_and_context(self):
        r = prompt()
        self.assertEqual(sorted(r), ["context", "route"])     # the core's switch decides whether either is applied
        check_v1(self, r["route"])
        self.assertEqual((r["route"]["route"], r["route"]["layer"]), ("balanced", "rule"))
        self.assertTrue(r["context"].startswith("[scout] route=balanced kind=build"))

    def test_unroutable_prompts_get_no_opinion(self):
        for text in ("hi", "/clear the context", "<system-reminder>be good</system-reminder>", ""):
            self.assertEqual(prompt(text), {})

    def test_other_events_get_no_opinion(self):
        self.assertEqual(rita.simulate("session_start", {}), {})
        self.assertEqual(rita.simulate("session_end", {}), {})

    def test_strategy_and_table_overrides_from_the_profile(self):
        self.assertEqual(prompt("build the thing please", {"strategy": "rules"})["route"]["layer"], "default")
        self.assertEqual(prompt("build the thing please", {"default": "fast", "strategy": "rules"})["route"]["route"], "fast")
        r = prompt("groom the zebra today", {"rules": [{"when": ["zebra"], "route": "deep"}]})
        self.assertEqual((r["route"]["route"], r["route"]["layer"]), ("deep", "rule"))

    def test_seeded_red_bad_tables_are_no_opinion_not_an_error(self):
        r, err = quiet(lambda: prompt(config={"default": "nowhere"}))
        self.assertEqual(r, {})
        self.assertIn("no decision", err)
        r, _ = quiet(lambda: prompt(config={"data_dir": "/nonexistent/dir", "rules": "not a list"}))
        self.assertEqual(r, {})

    def test_a_bug_in_the_router_is_no_opinion(self):
        with mock.patch.object(main, "decide", side_effect=RuntimeError("bug")):
            r, err = quiet(prompt)
        self.assertEqual(r, {})
        self.assertIn("RuntimeError", err)

    def test_proven_layer_reads_the_store_only_when_asked(self):
        rows = [{"key": f"runs/{i}", "value": {"task_class": "build", "route": "deep", "grade": 0.9, "usd": 0.1}} for i in range(5)]
        with mock.patch.object(rita.api, "store_list", return_value=rows) as sl:
            r = prompt("build the thing please", {"proven": True})
            self.assertEqual((r["route"]["route"], r["route"]["layer"]), ("deep", "proven"))
            self.assertEqual(sl.call_args.args, ("runs/",))
            sl.reset_mock()
            self.assertEqual(prompt("build the thing please")["route"]["layer"], "class")
            sl.assert_not_called()

    def test_a_broken_store_skips_the_proven_layer(self):
        with mock.patch.object(rita.api, "store_list", side_effect=rita.ApiError("store", "down")):
            r = prompt("build the thing please", {"proven": True})
        self.assertEqual(r["route"]["layer"], "class")
        self.assertEqual(r["route"]["errors"], ["proven: ApiError"])


class ActionTest(unittest.TestCase):
    def test_decide(self):
        r = rita.simulate_invoke("decide", {"task": "there is an outage in checkout"})["result"]
        check_v1(self, r["route"])
        self.assertEqual((r["route"]["route"], r["route"]["owner"], r["routable"]), ("deep", "sre", True))
        self.assertTrue(r["context"].startswith("[scout]"))
        r = rita.simulate_invoke("decide", {"task": "build the thing", "strategy": "rules"})["result"]
        self.assertEqual(r["route"]["layer"], "default")

    def test_decide_needs_a_task(self):
        for args in ({}, {"task": ""}, {"task": 3}):
            self.assertEqual(rita.simulate_invoke("decide", args)["error"]["code"], "bad_request")

    def test_eval_runs_the_rig(self):
        r = rita.simulate_invoke("eval", {"only": ["jargon-two-terms"]})["result"]
        self.assertEqual(r["scores"], {"jargon-two-terms": 0.97})
        self.assertEqual(r["failed_checks"], {"jargon-two-terms": ["route"]})
        json.dumps(r)
        full = rita.simulate_invoke("eval", {})["result"]
        self.assertEqual((full["total"], full["passed"], full["n"]), (0.996, 7, 7))
        self.assertEqual(rita.simulate_invoke("eval", {"only": ["nope"]})["error"]["code"], "unknown_scenario")


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_the_plugin(self):
        with open(os.path.join(ROOT, "plugin.toml"), "rb") as f:
            man = tomllib.load(f)
        self.assertEqual(man["plugin"]["name"], os.path.basename(ROOT))
        self.assertEqual(man["plugin"]["kinds"], ["router"])
        self.assertEqual(man["run"]["tier"], "warm")
        self.assertEqual(man["capabilities"]["events"], ["prompt"])     # a router may not subscribe to tool events
        self.assertEqual(sorted(man["actions"]), sorted(rita._actions))
        self.assertLessEqual(man["run"]["deadline_ms"], 250)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, man["run"]["command"][1])))


if __name__ == "__main__":
    unittest.main()
