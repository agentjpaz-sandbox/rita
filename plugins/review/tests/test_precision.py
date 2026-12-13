import unittest

from rita_review import precision
from tests.helpers import finding, fixture

DIFF = fixture("seeded-defect.patch")
ADDED_41 = '    discount = eval(request.args.get("discount", "0"))'


def f(n=1, lens="adversarial-reviewer", **over):
    return dict(finding(**over), id=f"{lens}-{n}", lens=lens, verdict=over.pop("verdict", "real") if "verdict" in over else "real")


def gate(findings, levers=precision.DEFAULT, **kw):
    return precision.gate(findings, DIFF, frozenset(levers), **kw)


class AddedLines(unittest.TestCase):
    def test_new_side_line_numbers(self):
        added = precision.added_lines(DIFF)
        self.assertEqual(added, {"src/pay.py": {41: ADDED_41, 42: "    total = total - discount"}})

    def test_several_files_deletions_and_no_newline_marker(self):
        diff = (
            "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n\\ No newline at end of file\n"
            "diff --git a/gone.txt b/gone.txt\n--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n"
            "diff --git a/new.txt b/new.txt\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+first\n+second\n"
        )
        self.assertEqual(precision.added_lines(diff), {"a.txt": {2: "TWO"}, "new.txt": {1: "first", 2: "second"}})

    def test_an_added_line_that_looks_like_a_header_is_a_line(self):
        diff = "diff --git a/n.md b/n.md\n--- a/n.md\n+++ b/n.md\n@@ -1 +1,2 @@\n x\n+++ b/evil.py\n"
        self.assertEqual(precision.added_lines(diff), {"n.md": {2: "++ b/evil.py"}})


class Levers(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(precision.parse_levers(None), precision.DEFAULT)
        self.assertEqual(precision.parse_levers("default"), precision.DEFAULT)
        self.assertEqual(precision.parse_levers("none"), frozenset())
        self.assertEqual(precision.parse_levers("all"), frozenset(precision.LEVERS))
        self.assertEqual(precision.parse_levers("strict, dedupe"), frozenset({"strict", "dedupe"}))
        with self.assertRaises(ValueError):
            precision.parse_levers("anchor-line,made-up")

    def test_an_anchored_quoted_finding_blocks(self):
        keep, advisory, dups = gate([f()])
        self.assertEqual(([x["id"] for x in keep], advisory, dups), (["adversarial-reviewer-1"], [], []))

    def test_anchor_line_demotes_a_finding_on_an_untouched_line(self):
        keep, advisory, _ = gate([f(line=12)])
        self.assertEqual(keep, [])
        self.assertEqual(advisory[0]["demoted_by"], ["anchor-line"])

    def test_anchor_line_demotes_a_finding_in_another_file(self):
        _, advisory, _ = gate([f(file="src/other.py")])
        self.assertEqual(advisory[0]["demoted_by"], ["anchor-line", "anchor-quote"])

    def test_anchor_quote_needs_an_added_line_of_12_characters_whitespace_folded(self):
        _, advisory, _ = gate([f(evidence="it looks wrong", quote="")])
        self.assertEqual(advisory[0]["demoted_by"], ["anchor-quote"])
        keep, _, _ = gate([f(evidence='see   discount =   eval(request.args.get("discount",   "0"))  here', quote="")])
        self.assertEqual(len(keep), 1)
        keep, _, _ = gate([f(evidence="prose only", quote=ADDED_41.strip())])
        self.assertEqual(len(keep), 1, "the dedicated quote field counts as a quote")

    def test_levers_off_means_no_anchor_demotion(self):
        keep, advisory, _ = gate([f(line=12, evidence="x", quote="")], levers=())
        self.assertEqual((len(keep), advisory), (1, []))

    def test_suggestions_and_nits_never_block_under_the_severity_profile(self):
        for sev in ("suggestion", "nit"):
            _, advisory, _ = gate([f(severity=sev)], levers=())
            self.assertEqual(advisory[0]["demoted_by"], ["severity"], sev)

    def test_any_unrefuted_profile_lets_every_surviving_finding_block(self):
        keep, advisory, _ = gate([f(severity="nit")], severity_gates=False)
        self.assertEqual((len(keep), advisory), (1, []))

    def test_dedupe_collapses_to_the_most_severe_and_credits_every_lens(self):
        a = f(1, lens="adversarial-reviewer", severity="important")
        b = f(1, lens="structural-reviewer", severity="critical", line=42, evidence="src/pay.py:42:     total = total - discount", quote="total = total - discount")
        keep, _, dups = gate([a, b])
        self.assertEqual([x["id"] for x in keep], ["structural-reviewer-1"])
        self.assertEqual(keep[0]["lenses"], ["adversarial-reviewer", "structural-reviewer"])
        self.assertEqual(keep[0]["merged_ids"], ["adversarial-reviewer-1"])
        self.assertEqual([(d["id"], d["duplicate_of"]) for d in dups], [("adversarial-reviewer-1", "structural-reviewer-1")])

    def test_nothing_is_dropped(self):
        fs = [f(1), f(2, line=12), f(3, severity="nit"), f(1, lens="structural-reviewer", line=42, quote="total = total - discount")]
        keep, advisory, dups = gate(fs)
        self.assertEqual(sorted(x["id"] for x in keep + advisory + dups), sorted(x["id"] for x in fs))

    def test_consensus_needs_two_lenses_or_proof(self):
        lone = dict(f(), verdict="plausible", counterexample="", proof="")
        _, advisory, _ = gate([lone], levers={"consensus"})
        self.assertEqual(advisory[0]["demoted_by"], ["consensus"])
        keep, _, _ = gate([dict(lone, verdict="real", proof="quoted line and failing input")], levers={"consensus"})
        self.assertEqual(len(keep), 1)
        keep, _, _ = gate([lone, dict(lone, id="structural-reviewer-1", lens="structural-reviewer")], levers={"consensus", "dedupe"})
        self.assertEqual(len(keep), 1)

    def test_strict_needs_a_real_verdict_with_proof(self):
        _, advisory, _ = gate([dict(f(), verdict="plausible")], levers={"strict"})
        self.assertEqual(advisory[0]["demoted_by"], ["strict"])
        keep, _, _ = gate([f()], levers={"strict"})
        self.assertEqual(len(keep), 1)

    def test_style_findings(self):
        style = f(claim="The naming of this variable is inconsistent with the module.")
        keep, _, _ = gate([style])
        self.assertEqual(len(keep), 1, "style blocks where the tier says so and no linter covers the file")
        _, advisory, _ = gate([style], style_blocking=False)
        self.assertEqual(advisory[0]["demoted_by"], ["style-advisory-tier"])
        _, advisory, _ = gate([style], linters_ran={"ruff"})
        self.assertEqual(advisory[0]["demoted_by"], ["style-linter"])
        keep, _, _ = gate([f()], linters_ran={"ruff"})
        self.assertEqual(len(keep), 1, "a defect is not style")

    def test_verified_anchor_allows_a_quoted_relevant_line_outside_the_diff(self):
        head = {("src/pay.py", 12): "TAX_RATES = load_rates(DEFAULT_REGION)"}
        read = lambda file, line: head.get((file, line))  # noqa: E731
        outside = f(line=12, evidence="src/pay.py:12 TAX_RATES = load_rates(DEFAULT_REGION)", quote="")
        keep, _, _ = gate([outside], anchor="verified", read_line=read)
        self.assertEqual(len(keep), 1)
        _, advisory, _ = gate([dict(outside, evidence="made up")], anchor="verified", read_line=read)
        self.assertEqual(advisory[0]["demoted_by"], ["anchor-verified"])
        far = dict(outside, file="docs/unrelated.py")
        head[("docs/unrelated.py", 12)] = "TAX_RATES = load_rates(DEFAULT_REGION)"
        _, advisory, _ = gate([far], anchor="verified", read_line=read)
        self.assertEqual(advisory[0]["demoted_by"], [precision.FOLLOWUP])

    def test_merge_sources_before_the_verifier(self):
        a = f(1, severity="suggestion", counterexample="")
        b = f(1, lens="reliability-reviewer", severity="critical", line=43, counterexample="")
        c = f(2, line=300, claim="A wholly different problem about pagination limits elsewhere.", counterexample="page two is never read")
        merged, records = precision.merge_sources([a, b, c])
        self.assertEqual([m["id"] for m in merged], ["reliability-reviewer-1", "adversarial-reviewer-2"])
        self.assertEqual(merged[0]["lenses"], ["adversarial-reviewer", "reliability-reviewer"])
        self.assertEqual(merged[0]["merged_ids"], ["adversarial-reviewer-1"])
        self.assertIn("also adversarial-reviewer:", merged[0]["evidence"])
        self.assertEqual(records, [{"lead_id": "reliability-reviewer-1", "member_ids": ["reliability-reviewer-1", "adversarial-reviewer-1"], "lenses": ["adversarial-reviewer", "reliability-reviewer"]}])


if __name__ == "__main__":
    unittest.main()
