import copy
import os
import tomllib
import unittest

from rita_review import registry

# The 16 diff lenses of the source registry. Twelve ship here; four are organisation-specific.
SHIPPED = {
    "structural-reviewer": ("general", 2400),
    "adversarial-reviewer": ("judgment", 3600),
    "access-reviewer": ("general", 1800),
    "reliability-reviewer": ("general", 1800),
    "effect-test-reviewer": ("general", 1800),
    "producer-consumer-effect-reviewer": ("general", 1800),
    "gating-discipline-reviewer": ("general", 1800),
    "concurrency-ordering-reviewer": ("judgment", 1800),
    "deploy-verification-reviewer": ("general", 2400),
    "resource-reviewer": ("general", 1800),
    "prompt-reviewer": ("general", 1800),
    "architecture-refactoring-reviewer": ("judgment", 1800),
}
ORG_SPECIFIC = ("integration-reviewer", "code-reviewer", "intent-reviewer", "security-auditor")


def raw():
    with open(registry.DEFAULT_PATH, "rb") as fh:
        return tomllib.load(fh)


class Shipped(unittest.TestCase):
    def setUp(self):
        self.reg = registry.load()

    def test_lens_table(self):
        self.assertEqual({k: (v.kind, v.timeout_s) for k, v in self.reg.lenses.items()}, SHIPPED)
        for lens in self.reg.lenses.values():
            self.assertEqual(lens.mode, "isolated")
            self.assertEqual(lens.rounds, (1, 2))
            self.assertEqual(lens.max_turns, 4)
            self.assertEqual(lens.stall_s, 300)
            self.assertEqual(lens.bash, ("git grep", "git ls-files", "git blame"))
            self.assertTrue(os.path.isfile(lens.prompt_file))

    def test_organisation_specific_lenses_are_not_shipped(self):
        for lens_id in ORG_SPECIFIC:
            self.assertNotIn(lens_id, self.reg.lenses)
            with self.assertRaises(registry.RegistryError):
                self.reg.lens(lens_id)

    def test_stages_and_tiers(self):
        self.assertEqual((self.reg.verifier.batch, self.reg.verifier.timeout_s, self.reg.verifier.timeout_per_finding_s), (3, 600, 700))
        self.assertEqual(self.reg.synthesizer.kind, "judgment")
        self.assertEqual((self.reg.verifier.max_turns, self.reg.synthesizer.max_turns), (12, 4))
        self.assertEqual(set(self.reg.tiers), {"quick", "full", "hotfix"})
        self.assertEqual(len(self.reg.tier("quick").lenses), 3)
        self.assertEqual(len(self.reg.tier("full").lenses), 12)
        self.assertFalse(self.reg.tier("quick").rounds)
        self.assertEqual(self.reg.profile, "severity")
        self.assertEqual(set(self.reg.levers), {"anchor-line", "anchor-quote", "dedupe", "style-linter"})

    def test_select(self):
        self.assertEqual([x.id for x in self.reg.select("quick")], ["structural-reviewer", "adversarial-reviewer", "reliability-reviewer"])
        self.assertEqual([x.id for x in self.reg.select("quick", ["prompt-reviewer"])], ["prompt-reviewer"])

    def test_seeded_red_an_unregistered_lens_is_refused(self):
        with self.assertRaisesRegex(registry.RegistryError, "not registered"):
            self.reg.select("quick", ["made-up-reviewer"])
        with self.assertRaisesRegex(registry.RegistryError, "not defined"):
            self.reg.select("nightly")

    def test_followup_enum_comes_from_the_registry(self):
        ids = self.reg.followup_ids(["adversarial-reviewer"])
        self.assertEqual(set(ids), set(SHIPPED))


class Validation(unittest.TestCase):
    """Each rule of the registry, seen failing."""

    def bad(self, mutate, pattern):
        data = copy.deepcopy(raw())
        mutate(data)
        with self.assertRaisesRegex(registry.RegistryError, pattern):
            registry.parse(data)

    def test_good_registry_parses(self):
        registry.parse(raw())

    def test_timeout_is_required_per_lens(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].pop("timeout_s"), "timeout_s is required")

    def test_timeout_cannot_be_defaulted(self):
        self.bad(lambda d: d["defaults"].update(timeout_s=10), "unknown key 'timeout_s'")

    def test_kind_is_a_kind_not_a_model(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].update(kind="some-model-name"), "kind must be one of")

    def test_mode(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].update(mode="restricted"), "mode must be one of")

    def test_rounds(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].update(rounds=[3]), "rounds must be")

    def test_unknown_keys(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].update(model="x"), "unknown key 'model'")
        self.bad(lambda d: d.update(extra={}), "unknown top-level key")
        self.bad(lambda d: d["tiers"]["quick"].update(model="x"), "unknown key 'model'")

    def test_followup_target_must_be_registered(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].update(followup_targets=["ghost-reviewer"]), "not registered")

    def test_tier_lens_must_be_registered(self):
        self.bad(lambda d: d["tiers"]["quick"].update(lenses=["ghost-reviewer"]), "not registered")

    def test_bash_prefixes_that_can_write_are_refused(self):
        for prefix in ("git log", "git show --stat", "git diff", "git grep; rm -rf .", "git grep $(id)"):
            with self.subTest(prefix=prefix):
                self.bad(lambda d: d["lenses"]["access-reviewer"].update(bash=[prefix]), "never an allowed prefix|metacharacter")

    def test_samples_and_levers_and_profile(self):
        self.bad(lambda d: d["lenses"]["access-reviewer"].update(samples=0), "samples must be an integer")
        self.bad(lambda d: d["blocking"].update(levers=["made-up"]), "unknown precision lever")
        self.bad(lambda d: d["blocking"].update(profile="lenient"), "blocking.profile")

    def test_missing_prompt_file(self):
        self.bad(lambda d: d["lenses"].update({"ghost-reviewer": {"kind": "general", "timeout_s": 60}}), "prompt file")

    def test_stages_are_required(self):
        self.bad(lambda d: d["stages"].pop("verifier"), "stages.verifier is required")

    def test_stage_max_turns_must_be_a_positive_integer(self):
        self.bad(lambda d: d["stages"]["verifier"].update(max_turns=0), "stages.verifier.max_turns")
        self.bad(lambda d: d["stages"]["verifier"].update(max_turns="many"), "stages.verifier.max_turns")


if __name__ == "__main__":
    unittest.main()
