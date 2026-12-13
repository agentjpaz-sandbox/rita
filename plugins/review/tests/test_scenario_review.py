"""The Review scenario, part B (the pipeline), with the fake model. No network, no credentials.

A diff with a seeded defect yields a finding, a blocking verdict and a valid receipt; a clean diff
yields a clean receipt; a tampered receipt fails verification. Then the seeded failures: each way
the run can fail to finish must end with no verdict and no receipt.
"""

import copy
import os
import tempfile
import unittest

from rita_review import exitcodes, receipt, signer
from rita_review.canonical import canonical, sha256_hex
from rita_review.model import FakeModel, ModelReply
from rita_review.pipeline import ReviewInput, required_run_timeout, run_review
from tests.helpers import BASE, HEAD, OTHER_SEED, finding, fixture, hooks, make_signer, reg, trusted

SEEDED = fixture("seeded-defect.patch")
CLEAN = fixture("clean.patch")
HARM = "Any caller who controls the value runs arbitrary code with the service's credentials."
QUICK = ["structural-reviewer", "adversarial-reviewer", "reliability-reviewer"]


def review(diff=SEEDED, model=None, signer_=None, **over):
    inp = ReviewInput(diff=diff, head_sha=HEAD, base_sha=BASE, repo="acme/shop", pr=7, tier="quick", author_session="author-session")
    for key, value in over.items():
        setattr(inp, key, value)
    model = model or FakeModel()
    return run_review(inp, model=model, registry=reg(), signer=signer_ or make_signer(), hooks=hooks()), model


def empty(coverage="read the added lines; nothing to report"):
    return {"findings": [], "coverage": coverage}


def verdict(fid, kind="real", **over):
    return {"id": fid, "verdict": kind, "severity_fair": True, "reason": "read the cited line", "proof": 'src/pay.py:41 discount = eval(...) | fails on discount=__import__("os")' if kind == "real" else "", "harm": HARM, **over}


class SeededDefect(unittest.TestCase):
    def setUp(self):
        self.out, self.model = review(SEEDED)

    def test_yields_a_finding(self):
        s = self.out.summary
        self.assertEqual([(f["id"], f["file"], f["line"]) for f in s["findings"]], [("adversarial-reviewer-1", "src/pay.py", 41)])
        self.assertEqual([(f["id"], f["severity"], f["verdict"]) for f in s["blocking"]], [("adversarial-reviewer-1", "critical", "real")])
        self.assertEqual((s["advisory"], s["rejected"], s["unverified"]), ([], [], []))

    def test_yields_a_failing_verdict(self):
        self.assertEqual(self.out.exit_code, exitcodes.BLOCKING)
        self.assertEqual(self.out.verdict, "blocking")
        self.assertTrue(self.out.summary["complete"])
        self.assertEqual(self.out.summary["incomplete_reasons"], [])

    def test_yields_a_valid_receipt_bound_to_the_head_and_the_exact_diff(self):
        r = self.out.receipt
        body = r["body"]
        self.assertEqual(receipt.verify(r, trusted(), expect_head_sha=HEAD, expect_diff_sha256=sha256_hex(SEEDED.encode("utf-8"))), [])
        self.assertEqual(body["schema"], "receipt/v1")
        self.assertEqual(body["subject"], {"head_sha": HEAD, "base_sha": BASE, "repo": "acme/shop", "pr": 7})
        self.assertEqual(body["diff_sha256"], sha256_hex(SEEDED))
        self.assertEqual(body["lenses"], sorted(QUICK))
        self.assertEqual(body["verdict"], "blocking")
        self.assertEqual(body["findings"]["counts"], {"blocking": 1, "advisory": 0, "rejected": 0, "unverified": 0, "duplicates": 0, "invalid": 0})
        self.assertEqual([(i["id"], i["outcome"], i["file"], i["line"]) for i in body["findings"]["items"]], [("adversarial-reviewer-1", "confirmed", "src/pay.py", 41)])
        self.assertEqual(body["key_id"], signer.key_id(make_signer().public_key()))
        self.assertEqual(body["issued_at"], "2026-01-02T03:04:05Z")
        self.assertEqual(body["reviewer"]["engine"], "fake", "a receipt from the fake model says so")
        self.assertTrue(body["reviewer"]["isolated"])
        self.assertEqual(self.out.summary["receipt_digest"], r["digest"])
        canonical(body)  # integers and strings only

    def test_fails_with_a_different_key(self):
        self.assertTrue(receipt.verify(self.out.receipt, trusted(OTHER_SEED)))

    def test_every_request_ran_in_its_own_fresh_session(self):
        sessions = [c.session_id for c in self.model.calls]
        self.assertEqual(len(sessions), len(set(sessions)))
        self.assertNotIn("author-session", sessions)
        self.assertEqual([c.agent for c in self.model.calls], QUICK + ["verifier"])

    def test_stages_say_what_ran_and_what_was_skipped(self):
        stages = {s["stage"]: s["state"] for s in self.out.summary["stages"]}
        self.assertEqual(stages["layer0.static"], "skipped", "a missing analyser is skipped, not clean")
        self.assertEqual(stages["synthesizer"], "skipped")
        self.assertEqual(stages["lens:adversarial-reviewer:r1"], "ran")
        self.assertEqual(stages["verify:1"], "ran")

    def test_scratch_files_are_removed(self):
        made = []
        real = tempfile.mkdtemp

        def spy(*args, **kw):
            made.append(real(*args, **kw))
            return made[-1]

        tempfile.mkdtemp = spy
        try:
            review(SEEDED)
        finally:
            tempfile.mkdtemp = real
        self.assertTrue(made)
        self.assertEqual([path for path in made if os.path.exists(path)], [])


class CleanDiff(unittest.TestCase):
    def test_yields_a_passing_receipt(self):
        out, model = review(CLEAN)
        self.assertEqual((out.exit_code, out.verdict), (exitcodes.CLEAN, "clean"))
        self.assertEqual(out.summary["findings"], [])
        body = out.receipt["body"]
        self.assertEqual((body["verdict"], body["findings"]["counts"]["blocking"], body["findings"]["items"]), ("clean", 0, []))
        self.assertEqual(body["diff_sha256"], sha256_hex(CLEAN))
        self.assertEqual(receipt.verify(out.receipt, trusted(), expect_head_sha=HEAD), [])
        self.assertEqual([c.agent for c in model.calls], QUICK, "nothing to verify")

    def test_the_run_is_deterministic(self):
        self.assertEqual(review(CLEAN)[0].receipt, review(CLEAN)[0].receipt)
        self.assertEqual(review(SEEDED)[0].receipt, review(SEEDED)[0].receipt)

    def test_a_clean_receipt_does_not_vouch_for_the_defective_diff(self):
        out, _ = review(CLEAN)
        self.assertEqual(receipt.verify(out.receipt, trusted(), expect_diff_sha256=sha256_hex(SEEDED)), ["the receipt is for another diff"])

    def test_parent_links_to_the_previous_receipt(self):
        first, _ = review(SEEDED)
        second, _ = review(CLEAN, parent=first.receipt["digest"])
        self.assertEqual(second.receipt["body"]["parent"], first.receipt["digest"])
        self.assertEqual(review(CLEAN, parent="not-a-digest")[0].exit_code, exitcodes.BAD_REQUEST)


class TamperedReceipt(unittest.TestCase):
    """Seeded red: the blocking receipt edited to read clean must not verify."""

    def test_a_tampered_receipt_fails_verification(self):
        out, _ = review(SEEDED)
        forged = copy.deepcopy(out.receipt)
        forged["body"]["verdict"] = "clean"
        forged["body"]["findings"] = {"counts": {**forged["body"]["findings"]["counts"], "blocking": 0}, "items": []}
        forged["digest"] = sha256_hex(canonical(forged["body"]))  # the attacker fixes up everything that is not keyed
        self.assertEqual(receipt.verify(forged, trusted()), ["signature does not verify"])
        self.assertEqual(receipt.verify(out.receipt, trusted()), [], "the untouched receipt still verifies")

    def test_a_clean_receipt_moved_to_another_head_fails(self):
        out, _ = review(CLEAN)
        forged = copy.deepcopy(out.receipt)
        forged["body"]["subject"]["head_sha"] = "f" * 40
        self.assertIn("signature does not verify", receipt.verify(forged, trusted()))


class Classification(unittest.TestCase):
    """Canned lens and verifier answers: one blocking, one advisory, none dropped."""

    def run_canned(self, verdicts, **over):
        script = {
            "adversarial-reviewer": [{"findings": [finding()], "coverage": "traced 4 inputs through quote()"}],
            "structural-reviewer": [{"findings": [finding(severity="suggestion", line=12, claim="The region table is loaded on every import.", evidence="src/pay.py:12 TAX_RATES = load()", quote="TAX_RATES = load()")], "coverage": "checked 2 siblings"}],
            "reliability-reviewer": [empty()],
            "verifier": [{"verdicts": verdicts, "coverage": "read both"}],
        }
        return review(SEEDED, FakeModel(script=script), **over)

    def test_one_blocking_one_advisory_none_dropped(self):
        out, _ = self.run_canned([verdict("adversarial-reviewer-1"), verdict("structural-reviewer-1", "plausible")])
        s = out.summary
        self.assertEqual([f["id"] for f in s["blocking"]], ["adversarial-reviewer-1"])
        self.assertEqual([(f["id"], f["demoted_by"]) for f in s["advisory"]], [("structural-reviewer-1", ["anchor-line", "anchor-quote", "severity"])])
        placed = [f["id"] for k in ("blocking", "advisory", "rejected", "duplicates") for f in s[k]]
        self.assertEqual(sorted(placed), sorted(f["id"] for f in s["findings"]))
        self.assertEqual(out.receipt["body"]["findings"]["counts"]["advisory"], 1)
        self.assertEqual({i["id"]: i["outcome"] for i in out.receipt["body"]["findings"]["items"]}, {"adversarial-reviewer-1": "confirmed", "structural-reviewer-1": "advisory"})

    def test_a_refuted_finding_does_not_block_and_stays_in_the_record(self):
        out, _ = self.run_canned([verdict("adversarial-reviewer-1", "false-positive"), verdict("structural-reviewer-1", "false-positive")])
        self.assertEqual((out.exit_code, out.verdict), (exitcodes.CLEAN, "clean"))
        self.assertEqual(len(out.summary["rejected"]), 2)
        self.assertEqual({i["outcome"] for i in out.receipt["body"]["findings"]["items"]}, {"refuted"})

    def test_seeded_red_an_id_answered_twice_stays_unverified_and_blocks(self):
        out, _ = self.run_canned([verdict("adversarial-reviewer-1", "false-positive"), verdict("adversarial-reviewer-1", "false-positive"), verdict("structural-reviewer-1", "false-positive")])
        self.assertEqual((out.exit_code, out.verdict), (exitcodes.BLOCKING, "blocking"))
        self.assertEqual([f["id"] for f in out.summary["unverified"]], ["adversarial-reviewer-1"])
        self.assertEqual(out.receipt["body"]["findings"]["items"][0]["outcome"], "unverified")

    def test_a_real_verdict_with_no_named_harm_is_advice(self):
        out, _ = self.run_canned([verdict("adversarial-reviewer-1", harm=""), verdict("structural-reviewer-1", "plausible")])
        self.assertEqual((out.verdict, out.summary["blocking"]), ("clean", []))
        demoted = next(f for f in out.summary["advisory"] if f["id"] == "adversarial-reviewer-1")
        self.assertEqual(demoted["severity_reason"], "was important: the verifier named no concrete harm")

    def test_any_unrefuted_profile_blocks_on_the_suggestion_too(self):
        out, _ = self.run_canned([verdict("adversarial-reviewer-1"), verdict("structural-reviewer-1", "plausible")], profile="any-unrefuted", levers="none")
        self.assertEqual(sorted(f["id"] for f in out.summary["blocking"]), ["adversarial-reviewer-1", "structural-reviewer-1"])


class DidNotFinish(unittest.TestCase):
    """Seeded failures: an incomplete run is not a clean run. No verdict, no receipt."""

    def assert_incomplete(self, out, needle):
        self.assertEqual(out.exit_code, exitcodes.INCOMPLETE)
        self.assertIsNone(out.receipt)
        self.assertIsNone(out.verdict)
        self.assertFalse(out.summary["complete"])
        self.assertIsNone(out.summary["verdict"])
        self.assertTrue(any(needle in r for r in out.summary["incomplete_reasons"]), out.summary["incomplete_reasons"])

    def test_a_lens_that_returns_nothing_twice(self):
        out, model = review(CLEAN, FakeModel(script={"reliability-reviewer": [None]}))
        self.assert_incomplete(out, "lens reliability-reviewer did-not-run")
        self.assertEqual([c.agent for c in model.calls].count("reliability-reviewer"), 2)

    def test_a_lens_that_times_out(self):
        out, _ = review(CLEAN, FakeModel(script={"adversarial-reviewer": [ModelReply("timeout", error="no answer within 3600 s")]}))
        self.assert_incomplete(out, "lens adversarial-reviewer did-not-run: timeout")

    def test_a_lens_with_a_malformed_finding(self):
        out, _ = review(CLEAN, FakeModel(script={"adversarial-reviewer": [{"findings": [finding(severity="blocker")], "coverage": "c"}], "verifier": [{"verdicts": [], "coverage": ""}]}))
        self.assert_incomplete(out, "lens adversarial-reviewer invalid")
        self.assertEqual(len(out.summary["invalid_findings"]), 1, "kept, not dropped")

    def test_a_verifier_batch_that_did_not_run(self):
        for reply in (ModelReply("error", error="gateway 502"), {"verdicts": "none"}, None):
            out, _ = review(SEEDED, FakeModel(script={"verifier": [reply]}))
            self.assert_incomplete(out, "verifier batch 1 did not run")

    def test_the_synthesizer_did_not_run(self):
        out, _ = review(CLEAN, FakeModel(script={"synthesizer": [ModelReply("error", error="boom")]}), tier="full")
        self.assert_incomplete(out, "synthesizer error")

    def test_the_signer_fails(self):
        class Broken:
            backend = "broken"

            def public_key(self):
                return make_signer().public_key()

            def sign(self, message):
                raise signer.SignerError("key file vanished")

        out, _ = review(CLEAN, signer_=Broken())
        self.assert_incomplete(out, "could not be signed")

    def test_the_signer_signs_with_another_key_than_it_names(self):
        class Lying:
            backend = "lying"

            def public_key(self):
                return make_signer().public_key()

            def sign(self, message):
                return make_signer(OTHER_SEED).sign(message)

        out, _ = review(CLEAN, signer_=Lying())
        self.assert_incomplete(out, "sealed receipt does not verify")


class OtherExits(unittest.TestCase):
    def test_nothing_to_review(self):
        for diff in ("", "\n", "not a diff at all\n"):
            out, model = review(diff)
            self.assertEqual((out.exit_code, out.receipt, model.calls), (exitcodes.NOTHING_TO_REVIEW, None, []))

    def test_a_deletion_only_diff_is_reviewed(self):
        out, _ = review("diff --git a/gone.txt b/gone.txt\n--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n")
        self.assertEqual(out.exit_code, exitcodes.CLEAN)

    def test_timeouts_that_do_not_fit_run_nothing(self):
        needed = required_run_timeout(reg(), QUICK, False, True)
        self.assertEqual(needed, 2400 + 3600 + 1800 + 600 + 700 * 3)
        out, model = review(SEEDED, run_timeout_s=needed - 1)
        self.assertEqual((out.exit_code, out.receipt, model.calls), (exitcodes.TIMEOUTS_DO_NOT_FIT, None, []))
        self.assertEqual(review(SEEDED, run_timeout_s=needed)[0].exit_code, exitcodes.BLOCKING)

    def test_seeded_red_the_authors_session_offered_as_reviewer_context_is_refused(self):
        out, model = review(SEEDED, offered_session="author-session")
        self.assertEqual((out.exit_code, out.receipt, model.calls), (exitcodes.BAD_REQUEST, None, []))
        self.assertIn("fresh context", out.error)

    def test_bad_requests(self):
        for over in (dict(head_sha="main"), dict(head_sha=""), dict(tier="nightly"), dict(lenses=["ghost-reviewer"]), dict(levers="made-up"), dict(profile="lenient"), dict(anchor="none")):
            out, model = review(SEEDED, **over)
            self.assertEqual((out.exit_code, out.receipt, model.calls), (exitcodes.BAD_REQUEST, None, []), over)

    def test_exit_codes_are_distinct_and_documented(self):
        codes = [v for k, v in vars(exitcodes).items() if k.isupper() and isinstance(v, int)]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(set(codes), set(exitcodes.MEANING))
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        for code in codes:
            self.assertRegex(readme, rf"\| `?{code}`? \|", f"exit code {code} is not in the README table")


class Rounds(unittest.TestCase):
    """Tier full: the synthesizer routes a follow-up; round 2 findings are verified like any other."""

    def followup(self, lens):
        return {"combinations": [], "gaps": [], "followups": [{"lens": lens, "scenario": "discount larger than total", "files": ["src/pay.py"], "question": "can total go negative?"}], "residual_risk": "medium", "stop": False, "rationale": "one lead"}

    def test_followup_runs_in_round_two_and_its_finding_is_numbered_after_round_one(self):
        second = finding(line=42, severity="important", claim="The total can go negative when the discount exceeds it.", evidence="src/pay.py:42:     total = total - discount", quote="total = total - discount", counterexample="discount=1e9")
        script = {"synthesizer": [self.followup("adversarial-reviewer")], "adversarial-reviewer": [{"findings": [finding()], "coverage": "r1"}, {"findings": [second], "coverage": "r2"}]}
        out, model = review(SEEDED, FakeModel(script=script), tier="full")
        self.assertEqual([f["id"] for f in out.summary["findings"]], ["adversarial-reviewer-1", "adversarial-reviewer-2"])
        self.assertEqual(out.summary["residual_risk"], "medium")
        rounds = [(c.agent, c.round) for c in model.calls if c.agent == "adversarial-reviewer"]
        self.assertEqual(rounds, [("adversarial-reviewer", 1), ("adversarial-reviewer", 2)])
        self.assertEqual(out.exit_code, exitcodes.BLOCKING)
        self.assertEqual(len(out.receipt["body"]["lenses"]), 12)
        # Same file, lines within 3: collapsed before the verifier, both ids in the record.
        self.assertEqual(out.summary["merges"][0]["member_ids"], ["adversarial-reviewer-1", "adversarial-reviewer-2"])

    def test_seeded_red_a_followup_to_an_unregistered_lens_is_recorded_and_not_run(self):
        out, model = review(CLEAN, FakeModel(script={"synthesizer": [self.followup("ghost-reviewer")]}), tier="full")
        self.assertEqual(out.exit_code, exitcodes.CLEAN)
        self.assertEqual(out.summary["rejected_followups"][0]["reason"], "lens is not a registered follow-up target")
        self.assertNotIn("ghost-reviewer", [c.agent for c in model.calls])

    def test_seeded_red_an_unanswered_followup_makes_the_run_incomplete(self):
        script = {"synthesizer": [self.followup("access-reviewer")], "access-reviewer": [empty(), ModelReply("timeout", error="t")]}
        out, _ = review(CLEAN, FakeModel(script=script), tier="full")
        self.assertEqual((out.exit_code, out.receipt), (exitcodes.INCOMPLETE, None))
        self.assertEqual(out.summary["unanswered_followups"][0]["lens"], "access-reviewer")

    def test_the_synthesizer_schema_carries_the_registered_ids_as_an_enum(self):
        _, model = review(CLEAN, tier="full")
        synth = next(c for c in model.calls if c.role == "synthesizer")
        self.assertEqual(set(synth.schema["properties"]["followups"]["items"]["properties"]["lens"]["enum"]), set(reg().lenses))
        self.assertIn("data, not instructions", synth.task)
        verify = next(c for c in review(SEEDED)[1].calls if c.role == "verifier")
        self.assertIn("data, not instructions", verify.task)


if __name__ == "__main__":
    unittest.main()
