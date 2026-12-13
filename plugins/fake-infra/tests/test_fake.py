"""The fake provider: the policy matrix (verb x tag x grant), real diffs, mutations and fault knobs."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "tests", "e2e", "scenarios-infra")))
from harness import READ_VERBS, WRITE_VERBS, Sandbox  # noqa: E402


class FakeProvider(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox("fake-infra")
        self.addCleanup(self.sb.close)

    def state(self):
        with open(self.sb.state_file) as f:
            return json.load(f)

    def set_faults(self, **faults):
        state = self.state()
        state["faults"] = faults
        with open(self.sb.state_file, "w") as f:
            json.dump(state, f)

    def args(self, verb, target, grant):
        args = dict(self.sb.sample[verb], target=target)
        if verb == "apply":
            args["plan_hash"] = self.sb.plan_hash(target)
        self.sb.grants = {f"infra:{target}:destroy:deployment/web" if verb == "destroy" else f"infra:{target}"} if grant else set()
        return args

    def test_matrix_every_verb_by_tag_by_grant(self):
        for verb in READ_VERBS + WRITE_VERBS:
            for target in ("dev", "prod"):
                for grant in (False, True):
                    sb = Sandbox("fake-infra")
                    self.addCleanup(sb.close)
                    self.sb = sb
                    reply = sb.invoke(verb, self.args(verb, target, grant))
                    refused = (reply.get("error") or {}).get("code") == "grant_required"
                    should_refuse = (not grant) and (verb == "destroy" or (verb in WRITE_VERBS and target == "prod"))
                    self.assertEqual(refused, should_refuse, f"{verb} on {target}, grant={grant}: {reply}")

    def test_seeded_red_prod_write_without_grant_changes_nothing(self):
        before = self.state()
        reply = self.sb.invoke("scale", {"target": "prod", "resource": "deployment/web", "replicas": 0})
        self.assertEqual(reply["error"]["code"], "grant_required")
        self.assertIn("infra:prod", reply["error"]["message"])
        self.assertEqual(self.state(), before)

    def test_plan_is_a_real_diff_and_apply_makes_it_true(self):
        desired = {"deployment/web": {"replicas": 1, "image": "web:2"}, "job/migrate": {"image": "m:1"}, "deployment/old": None}
        plan = self.sb.invoke("plan", {"target": "dev", "desired": desired})["result"]
        self.assertEqual([(c["op"], c["resource"]) for c in plan["data"]["changes"]], [("change", "deployment/web"), ("add", "job/migrate")])
        applied = self.sb.invoke("apply", {"target": "dev", "desired": desired, "plan_hash": plan["data"]["plan_hash"]})["result"]
        self.assertEqual(applied["state"], "ran")
        self.assertEqual(self.state()["resources"]["deployment/web"]["image"], "web:2")
        again = self.sb.invoke("plan", {"target": "dev", "desired": desired})["result"]
        self.assertEqual(again["state"], "clean")

    def test_apply_refuses_when_the_plan_changed(self):
        plan_hash = self.sb.plan_hash("dev")
        reply = self.sb.invoke("apply", {"target": "dev", "desired": {"deployment/web": {"replicas": 1, "image": "web:3"}}, "plan_hash": plan_hash})
        self.assertEqual(reply["error"]["code"], "plan_changed")
        self.assertEqual(self.state()["mutations"], 0)

    def test_fault_fail_next_is_errored_with_that_exit(self):
        self.set_faults(fail_next={"restart": 7})
        result = self.sb.invoke("restart", {"target": "dev", "resource": "deployment/web"})["result"]
        self.assertEqual((result["state"], result["exit"]), ("errored", 7))
        self.assertEqual(self.sb.invoke("restart", {"target": "dev", "resource": "deployment/web"})["result"]["state"], "ran")

    def test_fault_partial_apply_is_errored_not_a_pass(self):
        self.set_faults(partial_apply=True)
        desired = {"deployment/web": {"replicas": 1, "image": "web:2"}, "job/migrate": {"image": "m:1"}}
        result = self.sb.invoke("apply", {"target": "dev", "desired": desired, "plan_hash": self.sb.plan_hash("dev") and
                                          self.sb.invoke("plan", {"target": "dev", "desired": desired})["result"]["data"]["plan_hash"]})["result"]
        self.assertEqual(result["state"], "errored")
        self.assertEqual(result["data"]["applied"], ["deployment/web"])

    def test_scale_is_bounded_by_the_target(self):
        reply = self.sb.invoke("scale", {"target": "dev", "resource": "deployment/web", "replicas": 2})
        self.assertEqual(reply["error"]["code"], "bound_exceeded")

    def test_logs_carry_the_planted_secret_for_masking_tests(self):
        lines = self.sb.invoke("logs", {"target": "dev", "resource": "deployment/web"})["result"]["data"]["lines"]
        self.assertTrue(any("sk-fake-PLANTED" in line for line in lines))

    def test_verify_with_a_failing_post_condition_is_errored(self):
        self.sb.targets["dev"]["verify"] = [{"name": "three-replicas", "resource": "deployment/web", "expect": {"replicas": 3}}]
        self.sb.write_targets()
        result = self.sb.invoke("verify", {"target": "dev"})["result"]
        self.assertEqual(result["state"], "errored")

    def test_verify_with_nothing_registered_is_errored_not_a_pass(self):
        self.sb.targets["dev"]["verify"] = []
        self.sb.write_targets()
        self.assertEqual(self.sb.invoke("verify", {"target": "dev"})["result"]["state"], "errored")

    def test_targets_come_from_the_core_by_config_get(self):
        self.sb.invoke("list", {"target": "dev"})
        self.assertEqual(self.sb.api_calls, [("config.get", {"key": "targets"})])

    def test_standalone_runs_read_targets_from_a_file_and_refuse_gated_writes(self):
        import subprocess
        main = os.path.join(os.path.dirname(__file__), "..", "main.py")
        env = dict(self.sb.env(), RITA_INFRA_TARGETS=self.sb.path("targets.json"))
        ok = subprocess.run([sys.executable, main, "list", '{"target": "dev"}'], env=env, text=True, capture_output=True)
        self.assertEqual(json.loads(ok.stdout)["result"]["data"]["resources"], ["deployment/web"])
        no = subprocess.run([sys.executable, main, "restart", '{"target": "prod", "resource": "deployment/web"}'], env=env, text=True, capture_output=True)
        self.assertEqual(json.loads(no.stdout)["error"]["code"], "grant_required")
        self.assertEqual(no.returncode, 1)

    def test_an_event_request_gets_no_opinion(self):
        import subprocess
        done = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "main.py")], env=self.sb.env(), text=True, capture_output=True,
                              input=json.dumps({"v": 1, "id": "e1", "event": "pre_tool", "input": {}}) + "\n" + json.dumps({"v": 2, "id": "e2", "invoke": "list"}) + "\n")
        first, second = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual(first, {"id": "e1"})
        self.assertEqual(second["error"]["code"], "unsupported_version")


if __name__ == "__main__":
    unittest.main()
