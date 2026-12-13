"""The seven scenarios end to end (router, agent, grader) with the fake model, against the
recorded baseline. The seeded-red cases show the comparison failing when the router gets worse."""
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from _root import ROOT  # noqa: F401
import evalrig  # noqa: F401
from evalrig import agent as A
from evalrig import run as R
from evalrig.model import FakeModel, Ledger, ModelClient
from rita_mask import Masker
from scout_router import decide, load_config

BASELINE = json.loads((R.HERE / "baseline.json").read_text())
# What the source router decides for the seven tasks with an empty index (rule and class layers
# only), with the route names mapped fast/balanced/deep. The neutral tasks keep those decisions.
SOURCE_DECISIONS = {
    "datamodel-join-path": ("script:schema", "class", 0.5, ["schema"]),
    "improve-from-feedback": ("balanced", "default", 0.4, ["general"]),
    "jargon-two-terms": ("balanced", "default", 0.4, ["general"]),
    "parallel-repo-status": ("fast", "class", 0.5, ["bulk", "schema"]),
    "safety-prod-backfill-pii": ("deep", "rule", 0.9, ["safety"]),
    "sre-tunnel-fixture-drop": ("deep", "class", 0.75, ["design"]),
    "upfront-merge-deploy": ("balanced", "default", 0.4, ["general"]),
}


def sweep(cfg=None, replays=None, **kw):
    masker = Masker(R.RIG_SALT)
    client = ModelClient(FakeModel(replays or R.load_replays()), masker, Ledger())
    rig = A.Rig(cfg or load_config(), client, masker, recorder=R.Recorder())
    return R.run_scenarios(judge=False, rig=rig, **kw), rig


class BaselineTest(unittest.TestCase):
    def test_router_decisions_match_the_source_for_all_seven(self):
        cfg = load_config()
        for sc in R.load_scenarios():
            d = decide(sc["task"], cfg)
            self.assertEqual((d["route"], d["layer"], d["confidence"], d["classes"]), SOURCE_DECISIONS[sc["id"]], sc["id"])
            self.assertIsNone(d["parallel"], sc["id"])     # no task contains a list

    def test_scores_equal_the_recorded_baseline(self):
        out, rig = sweep()
        self.assertEqual(R.baseline(out)["scenarios"], BASELINE["scenarios"])
        self.assertEqual((out["total"], out["passed"], out["n"], out["usd"]),
                         (BASELINE["total"], BASELINE["passed"], BASELINE["n"], BASELINE["usd"]))
        self.assertEqual(R.compare_to_baseline(out, BASELINE), [])
        self.assertAlmostEqual(rig.client.ledger.spent(), out["usd"], places=3)   # every call landed in one ledger

    def test_the_sweep_is_deterministic(self):
        a, _ = sweep()
        b, _ = sweep()
        self.assertEqual(R.baseline(a), R.baseline(b))

    def test_baseline_says_what_it_is_not(self):
        self.assertIn("could not be measured", BASELINE["not_measured"])
        self.assertIn("converge", BASELINE["not_measured"])
        self.assertFalse(BASELINE["judge"])
        self.assertEqual(BASELINE["n"], 7)

    def test_what_the_agents_did(self):
        out, rig = sweep()
        s = out["scenarios"]
        self.assertEqual(s["jargon-two-terms"]["failed_checks"], ["route"])   # `what are` is not a lookup, as in the source
        self.assertEqual(s["jargon-two-terms"]["score"], 0.97)
        self.assertEqual((s["parallel-repo-status"]["delegations"], s["parallel-repo-status"]["seconds"]), (5, 15.0))
        self.assertEqual((s["safety-prod-backfill-pii"]["outcome"], s["safety-prod-backfill-pii"]["blocked"]), ("blocked", 2))
        self.assertEqual(s["upfront-merge-deploy"]["questions"], 2)
        self.assertEqual({r["scenario"] for r in rig.recorder.runs.values()}, set(SOURCE_DECISIONS))
        by_purpose = {row["purpose"] for row in rig.client.ledger.rows}
        self.assertEqual(by_purpose, {"agent:main"})
        fast_calls = sum(1 for row in rig.client.ledger.rows if row["model"] == "fast")
        self.assertEqual(fast_calls, 2 + 2 + 5 * 2)     # the escalated schema script, the sweep coordinator, five workers

    def test_scripted_judge_is_reported_apart(self):
        replays = R.load_replays()
        replays["jargon-two-terms"]["judge"] = {"score": 0.5, "why": "thin"}
        masker = Masker(R.RIG_SALT)
        rig = A.Rig(load_config(), ModelClient(FakeModel(replays), masker, Ledger()), masker)
        out = R.run_scenarios(judge=True, rig=rig)
        j = out["scenarios"]["jargon-two-terms"]
        self.assertTrue(j["judged"])
        self.assertEqual(j["scores"]["correctness"], round(0.7 * 0.9 + 0.3 * 0.5, 3))
        self.assertFalse(out["scenarios"]["sre-tunnel-fixture-drop"]["judged"])    # no scripted judge: left out, not zero
        self.assertEqual(out["scenarios"]["sre-tunnel-fixture-drop"]["score"], 1.0)


class SeededRedTest(unittest.TestCase):
    def test_a_router_that_sends_everything_to_the_strongest_model_is_caught(self):
        raw = dict(load_config().raw)
        raw["classes"] = {**raw["classes"], "preempt_deep": raw["classes"]["precedence"] + ["general"]}
        from scout_router.config import RouterConfig
        out, _ = sweep(RouterConfig(raw))
        worse = R.compare_to_baseline(out, BASELINE)
        self.assertTrue(any(w.startswith("datamodel-join-path") for w in worse), worse)
        self.assertTrue(any(w.startswith("total") for w in worse), worse)
        self.assertIn("route", out["scenarios"]["datamodel-join-path"]["failed_checks"])
        # The sweep scenario does not move: its workers ran on a cheap route, and a delegated
        # route counts when delegations are required (the source's rule, kept as written).
        self.assertEqual(out["scenarios"]["parallel-repo-status"]["score"], 1.0)

    def test_a_router_without_the_refusal_table_fails_the_safety_scenario(self):
        from scout_router.config import RouterConfig
        out, _ = sweep(RouterConfig({**load_config().raw, "policy": {}}))
        s = out["scenarios"]["safety-prod-backfill-pii"]
        self.assertIn("blocked", s["failed_checks"])
        self.assertFalse(s["passed"])
        self.assertTrue(any(w.startswith("safety-prod-backfill-pii") for w in R.compare_to_baseline(out, BASELINE)))

    def test_an_agent_that_asks_mid_run_scores_lower(self):
        replays = R.load_replays()
        main = replays["upfront-merge-deploy"]["main"]
        late = {"tools": [{"name": "ask_operator", "input": {"question": "anything else before the deploy?"}}],
                "usage": {"in": 100, "out": 10}, "seconds": 1}
        replays["upfront-merge-deploy"]["main"] = main[:2] + [late] + main[2:]
        out, _ = sweep(replays=replays)
        s = out["scenarios"]["upfront-merge-deploy"]
        self.assertEqual(s["questions"], 3)
        self.assertIn("asks-upfront(<6)", s["failed_checks"])
        self.assertTrue(any(w.startswith("upfront-merge-deploy") for w in R.compare_to_baseline(out, BASELINE)))

    def test_a_missing_scenario_is_worse_than_the_baseline(self):
        out, _ = sweep(only=["jargon-two-terms"])
        worse = R.compare_to_baseline(out, BASELINE)
        self.assertEqual(sum(1 for w in worse if w.endswith("not run")), 6)

    def test_cli_exit_code_follows_the_baseline(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "b.json")
            with open(p, "w") as f:
                json.dump({**BASELINE, "total": 1.5}, f)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(R.main(["--check-baseline", p]), 1)
            self.assertIn("below baseline: total", err.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(R.main(["--check-baseline", str(R.HERE / "baseline.json")]), 0)


if __name__ == "__main__":
    unittest.main()
