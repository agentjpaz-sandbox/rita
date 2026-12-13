"""main.py through the SDK, with a scripted core answering its api calls. The real core and
daemon are exercised in tests/e2e."""
import json
import os
import tempfile
import time
import tomllib
import unittest

import helpers as h
import rita_sdk as rita

import main

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class Core:
    """Answers config.get and store.* the way the core does, from memory."""

    def __init__(self, config):
        self.config, self.store = config, {}

    def __call__(self, verb, args):
        if verb == "config.get":
            return (self.config or {}).get(args["key"]) if "key" in args else self.config
        if verb == "store.get":
            return self.store.get(args["key"])
        if verb == "store.put":
            self.store[args["key"]] = args["value"]
            return None
        if verb == "store.delete":
            self.store.pop(args["key"], None)
            return None
        if verb == "store.list":
            return [{"key": k, "value": v} for k, v in sorted(self.store.items()) if k.startswith(args.get("prefix", ""))]
        raise rita.ApiError("unknown_verb", verb)


class Main(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = {}
        now = time.time()
        for name, doc in (("plan-a", h.plan_doc()), ("sub-b", h.window_doc()), ("local-c", h.hosted_doc())):
            for key in ("fetched_at", "checked_at"):
                if key in doc:
                    doc[key] = now
            self.paths[name] = os.path.join(self.tmp.name, name + ".json")
            with open(self.paths[name], "w") as f:
                json.dump(doc, f)
        self.core = self.make()

    def make(self, **over):
        cfg = h.config(**over)
        for name, entry in cfg["pool_sources"].items():
            entry["path"] = self.paths[name]
        core = Core(cfg)
        rita.api._transport = core
        self.addCleanup(setattr, rita.api, "_transport", None)
        return core

    def prompt(self, decision=None):
        return rita._answer(rita.Event("prompt", {"prompt": "do the secret thing"}, "s1", decision))

    def test_prompt_after_another_router_constrains_that_decision_and_links_it(self):
        up = {"v": 1, "route": "deep", "kind": "build", "owner": "builder", "layer": "rule", "reason": "r", "alternatives": ["local"]}
        kept = self.prompt(up)["route"]
        self.assertEqual((kept["route"], kept["pool"], kept["adjusted"], kept["owner"]), ("deep", "sub-b", False, "builder"))
        os.unlink(self.paths["sub-b"])
        moved = self.prompt(up)["route"]
        self.assertEqual((moved["route"], moved["pool"], moved["adjusted"], moved["upstream"]["route"]), ("local", "local-c", True, "deep"))
        self.assertEqual(self.invoke("decide", {"upstream": up})["result"]["route"]["route"], "local")

    def invoke(self, action, args=None):
        return rita._invoke(action, args or {})

    def test_prompt_returns_a_decision_v1_route_and_logs_it(self):
        route = self.prompt()["route"]
        self.assertEqual((route["v"], route["route"], route["layer"], route["pool"], route["kind"]), (1, "balanced", "headroom", "sub-b", "default"))
        rows = [v for k, v in self.core.store.items() if k.startswith("decision/")]
        self.assertEqual((len(rows), rows[0]["pool"], rows[0]["event"]), (1, "sub-b", "prompt"))
        self.assertNotIn("secret thing", json.dumps(self.core.store))

    def test_no_readings_gives_context_and_never_a_route(self):
        for path in self.paths.values():
            os.remove(path)
        out = self.prompt()
        self.assertNotIn("route", out)
        self.assertIn("no model pool can take this task now", out["context"])

    def test_no_config_is_no_opinion_with_a_recorded_error(self):
        core = self.make()
        core.config = None
        self.assertEqual(self.prompt(), {})
        rows = [v for k, v in core.store.items() if k.startswith("decision/")]
        self.assertIn("task_kinds is empty", rows[0]["error"])

    def test_latch_actions_change_the_next_decision(self):
        self.core.config["signatures"] = {"plan-a": [{"pattern": r"usage limit reached.*?(?P<reset>\d+) seconds", "cause": "usage_limit", "reset": "seconds"}]}
        out = self.invoke("note_failure", {"engine": "plan-a", "error_tail": "exit status 1"})
        self.assertEqual(out["result"], {"latched": False, "record": None})
        out = self.invoke("note_failure", {"engine": "plan-a", "error_tail": "ERROR: usage limit reached; try again in 600 seconds"})
        self.assertTrue(out["result"]["latched"])
        self.assertEqual(self.invoke("decide", {"task_kind": "build"})["result"]["route"]["pool"], "sub-b")
        self.assertEqual(self.prompt()["route"]["pool"], "sub-b")
        self.assertEqual([r["engine"] for r in self.invoke("status")["result"]["latches"]], ["plan-a"])
        self.assertTrue(self.invoke("latch_clear", {"engine": "plan-a"})["result"]["cleared"])
        self.assertEqual(self.invoke("decide", {"task_kind": "build"})["result"]["route"]["pool"], "plan-a")
        out = self.invoke("latch_set", {"engine": "sub-b", "state": "degraded", "cause": "outage"})
        self.assertEqual(out["result"]["record"]["state"], "degraded")
        self.assertTrue(self.invoke("note_success", {"engine": "sub-b"})["result"]["cleared"])
        self.assertEqual(self.invoke("latch_set", {"engine": "", "state": "limited"})["error"]["code"], "bad_args")
        self.assertEqual(self.invoke("latch_set", {"engine": "e", "state": "up"})["error"]["code"], "bad_args")
        self.assertEqual(len(self.invoke("decisions", {"limit": 2})["result"]["decisions"]), 2)

    def test_manifest_matches_main(self):
        with open(os.path.join(ROOT, "plugin.toml"), "rb") as f:
            m = tomllib.load(f)
        self.assertEqual((m["plugin"]["name"], m["plugin"]["kinds"]), ("headroom", ["router"]))
        self.assertEqual(m["capabilities"]["events"], ["prompt"])  # a router may not subscribe to tool events
        self.assertEqual(set(m["actions"]), set(rita._actions))
        self.assertTrue(m["capabilities"]["store"])


if __name__ == "__main__":
    unittest.main()
