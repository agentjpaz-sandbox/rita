"""All four providers against the one contract, plus the seeded-red runs that prove the suite can fail."""
import filecmp
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "tests", "e2e", "scenarios-infra")))
import conformance  # noqa: E402
from harness import PLUGINS, Sandbox  # noqa: E402


class Conformance(unittest.TestCase):
    def run_suite(self, plugin, **kw):
        sandbox = Sandbox(plugin, **kw)
        self.addCleanup(sandbox.close)
        return conformance.check(sandbox)

    def test_fake_infra_conforms(self):
        self.assertEqual(self.run_suite("fake-infra"), [])

    def test_k3s_conforms(self):
        self.assertEqual(self.run_suite("k3s"), [])

    def test_fly_conforms(self):
        self.assertEqual(self.run_suite("fly"), [])

    def test_compose_conforms(self):
        self.assertEqual(self.run_suite("compose"), [])

    # seeded red: each planted bug must be caught ---------------------------------------------
    def seeded(self, bug):
        return self.run_suite("fake-infra", extra_env={"RITA_FAKE_INFRA_SEEDED_BUG": bug})

    def test_seeded_red_a_provider_without_the_write_gate_fails(self):
        fails = self.seeded("no-write-gate")
        self.assertTrue(any("apply on prod with no grant was not refused" in f for f in fails), fails)
        self.assertTrue(any("destroy on dev with no grant was not refused" in f for f in fails), fails)
        self.assertTrue(any("reached the backend" in f for f in fails), fails)

    def test_seeded_red_a_plan_that_changes_things_fails(self):
        fails = self.seeded("plan-mutates")
        self.assertTrue(any("plan included) changed the backend" in f for f in fails), fails)

    def test_seeded_red_a_provider_that_ignores_plan_hash_fails(self):
        fails = self.seeded("ignore-plan-hash")
        self.assertTrue(any("stale plan_hash" in f for f in fails), fails)

    def test_seeded_red_a_provider_that_believes_a_grant_id_in_the_arguments_fails(self):
        fails = self.seeded("trusts-args")
        self.assertTrue(any("forged in the arguments was not refused" in f for f in fails), fails)

    def test_the_contract_and_shim_copies_are_identical(self):
        for name in ("infra_contract.py", "shim.py"):
            for plugin in ("k3s", "fly", "compose"):
                self.assertTrue(filecmp.cmp(os.path.join(PLUGINS, "fake-infra", name), os.path.join(PLUGINS, plugin, name), shallow=False),
                                f"plugins/{plugin}/{name} differs from plugins/fake-infra/{name}; copy it again")


if __name__ == "__main__":
    unittest.main()
