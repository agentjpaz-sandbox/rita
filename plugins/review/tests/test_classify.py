"""The classification rules as a decision table."""

import unittest

from rita_review.classify import accepted_verdicts, classify
from rita_review.findings import finding_problems, split_lens_output, synth_output_problems, verifier_output_problems
from tests.helpers import finding

HARM = "Any caller runs arbitrary code with the service's credentials."
PROOF = "src/pay.py:41 eval(...) | fails on discount=__import__"


def f(n, **over):
    return dict(finding(**over), id=f"adversarial-reviewer-{n}", lens="adversarial-reviewer")


def v(n, verdict="real", **over):
    return {"id": f"adversarial-reviewer-{n}", "verdict": verdict, "severity_fair": True, "reason": "r", "proof": PROOF if verdict == "real" else "", "harm": HARM, **over}


def where(res, n):
    return sorted(k for k, items in res.items() if any(i["id"] == f"adversarial-reviewer-{n}" for i in items))


class AcceptedVerdicts(unittest.TestCase):
    def test_only_an_id_in_its_own_batch_counts(self):
        batches = [(["a-1"], {"verdicts": [{"id": "a-1", "verdict": "real"}, {"id": "b-1", "verdict": "false-positive"}]}), (["b-1"], {"verdicts": []})]
        self.assertEqual(set(accepted_verdicts(batches)), {"a-1"})

    def test_seeded_red_an_id_answered_twice_is_not_answered(self):
        batches = [(["a-1", "a-2"], {"verdicts": [{"id": "a-1", "verdict": "false-positive"}, {"id": "a-1", "verdict": "real"}, {"id": "a-2", "verdict": "real"}]})]
        self.assertEqual(set(accepted_verdicts(batches)), {"a-2"})

    def test_junk_is_ignored(self):
        self.assertEqual(accepted_verdicts([(["a-1"], {"verdicts": ["x", None, {"id": 3}]}), (["a-2"], {}), (["a-3"], None)]), {})


class Classify(unittest.TestCase):
    def test_no_verdict_is_unverified_and_stays_blocking(self):
        res = classify([f(1)], {})
        self.assertEqual(where(res, 1), ["blocking", "unverified"])
        self.assertEqual(res["blocking"][0]["verdict"], "unverified")

    def test_real_with_proof_and_harm_blocks_at_its_severity(self):
        res = classify([f(1)], {"adversarial-reviewer-1": v(1)})
        self.assertEqual(where(res, 1), ["blocking"])
        self.assertEqual((res["blocking"][0]["verdict"], res["blocking"][0]["severity"]), ("real", "important"))

    def test_real_without_proof_is_downgraded_to_plausible(self):
        for proof in ("", "short", "   eleven ch   "):
            res = classify([f(1)], {"adversarial-reviewer-1": v(1, proof=proof)})
            self.assertEqual(res["blocking"][0]["verdict"], "plausible", proof)
            self.assertIn("downgraded from real", res["blocking"][0]["verdict_reason"])
        res = classify([f(1)], {"adversarial-reviewer-1": v(1, proof="twelve chars")})
        self.assertEqual(res["blocking"][0]["verdict"], "real")

    def test_verifier_severity_replaces_the_lens_severity_when_valid(self):
        res = classify([f(1)], {"adversarial-reviewer-1": v(1, severity="critical")})
        self.assertEqual(res["blocking"][0]["severity"], "critical")
        res = classify([f(1)], {"adversarial-reviewer-1": v(1, severity="catastrophic")})
        self.assertEqual(res["blocking"][0]["severity"], "important")

    def test_no_named_harm_becomes_a_suggestion_with_the_reason_recorded(self):
        for harm in ("", "bad", None):
            res = classify([f(1, severity="critical")], {"adversarial-reviewer-1": v(1, harm=harm)})
            g = res["blocking"][0]
            self.assertEqual(g["severity"], "suggestion")
            self.assertEqual(g["severity_reason"], "was critical: the verifier named no concrete harm")

    def test_harm_rule_leaves_suggestions_alone(self):
        res = classify([f(1, severity="nit")], {"adversarial-reviewer-1": v(1, harm="")})
        self.assertEqual(res["blocking"][0]["severity"], "nit")
        self.assertNotIn("severity_reason", res["blocking"][0])

    def test_false_positive_is_rejected_at_every_severity_and_kept(self):
        for sev in ("critical", "important", "suggestion", "nit"):
            res = classify([f(1, severity=sev)], {"adversarial-reviewer-1": v(1, "false-positive")})
            self.assertEqual(where(res, 1), ["rejected"], sev)

    def test_refutation_wins_over_a_duplicate_annotation(self):
        verdicts = {"adversarial-reviewer-1": v(1), "adversarial-reviewer-2": v(2, "false-positive", duplicate_of="adversarial-reviewer-1")}
        res = classify([f(1), f(2, line=90)], verdicts)
        self.assertEqual(where(res, 2), ["rejected"])

    def test_duplicate_of_another_id_in_the_run(self):
        verdicts = {"adversarial-reviewer-1": v(1), "adversarial-reviewer-2": v(2, duplicate_of="adversarial-reviewer-1")}
        res = classify([f(1), f(2)], verdicts)
        self.assertEqual(where(res, 2), ["duplicates"])
        self.assertEqual(res["duplicates"][0]["duplicate_of"], "adversarial-reviewer-1")

    def test_duplicate_of_itself_or_of_an_unknown_id_is_ignored(self):
        for target in ("adversarial-reviewer-1", "ghost-9"):
            res = classify([f(1)], {"adversarial-reviewer-1": v(1, duplicate_of=target)})
            self.assertEqual(where(res, 1), ["blocking"], target)

    def test_every_finding_lands_somewhere(self):
        fs = [f(1), f(2), f(3), f(4)]
        verdicts = {"adversarial-reviewer-1": v(1), "adversarial-reviewer-2": v(2, "false-positive"), "adversarial-reviewer-3": v(3, "plausible", duplicate_of="adversarial-reviewer-1")}
        res = classify(fs, verdicts)
        placed = [i["id"] for k in ("blocking", "rejected", "duplicates") for i in res[k]]
        self.assertEqual(sorted(placed), sorted(x["id"] for x in fs))
        self.assertEqual(res["disputed"], [])


class FindingFormat(unittest.TestCase):
    def test_good_finding(self):
        self.assertEqual(finding_problems(finding()), [])

    def test_each_rule_seen_failing(self):
        cases = {
            "severity": dict(severity="blocker"),
            "file must be a non-empty": dict(file=""),
            "repo-relative": dict(file="/etc/passwd"),
            "repo-relative ": dict(file="../outside.py"),
            "line": dict(line=-1),
            "line ": dict(line="41"),
            "line  ": dict(line=True),
            "claim": dict(claim="  "),
            "evidence": dict(evidence=None),
            "verification": dict(verification="yes"),
            "quote must be a string": dict(quote=7),
            "counterexample is required": dict(counterexample=""),
        }
        for needle, over in cases.items():
            with self.subTest(needle=needle):
                self.assertTrue(any(needle.strip() in p for p in finding_problems(finding(**over))), finding_problems(finding(**over)))
        self.assertEqual(finding_problems("x"), ["finding is not an object"])

    def test_runner_assigns_id_and_lens_and_keeps_invalid_findings(self):
        out = {"findings": [finding(id="forged-1", lens="forged"), finding(severity="blocker"), finding(line=42)], "coverage": "read the hunk"}
        good, bad, coverage, problems = split_lens_output(out, "adversarial-reviewer", start=4)
        self.assertEqual([(g["id"], g["lens"]) for g in good], [("adversarial-reviewer-4", "adversarial-reviewer"), ("adversarial-reviewer-5", "adversarial-reviewer")])
        self.assertEqual(len(bad), 1)
        self.assertIn("severity", bad[0]["problems"][0])
        self.assertEqual((coverage, problems), ("read the hunk", []))

    def test_an_empty_list_without_coverage_is_not_an_answer(self):
        self.assertTrue(split_lens_output({"findings": []}, "x")[3])
        self.assertTrue(split_lens_output({"findings": "none", "coverage": "c"}, "x")[3])
        self.assertTrue(split_lens_output(None, "x")[3])
        self.assertEqual(split_lens_output({"findings": [], "coverage": "read 2 lines"}, "x")[3], [])

    def test_stage_answer_shapes(self):
        self.assertEqual(verifier_output_problems({"verdicts": [{"id": "a-1", "verdict": "real"}]}), [])
        self.assertTrue(verifier_output_problems({"verdicts": [{"id": "a-1", "verdict": "maybe"}]}))
        self.assertTrue(verifier_output_problems({}))
        ok = {"combinations": [], "gaps": [], "followups": [], "residual_risk": "low", "stop": True, "rationale": ""}
        self.assertEqual(synth_output_problems(ok), [])
        self.assertTrue(synth_output_problems({**ok, "residual_risk": "none"}))
        self.assertTrue(synth_output_problems({**ok, "followups": None}))


if __name__ == "__main__":
    unittest.main()
