"""The fly provider against a fake `fly` that records argv. These pin what the module builds; no flag
here has been checked against a real flyctl (see README.md)."""
import datetime
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "tests", "e2e", "scenarios-infra")))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
from harness import SECRET_TOKEN, Sandbox  # noqa: E402

import provider as fly  # noqa: E402

BATCH = {"image": "registry.example.com/batch:1", "vm_size": "shared-cpu-1x", "region": "ams", "ttl_seconds": 900,
         "name": "embed-1", "argv": ["sh", "-c", "run-batch"]}


def ago(seconds):
    return datetime.datetime.fromtimestamp(time.time() - seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def machine(ident, state, age, ttl=None, size="shared"):
    meta = {} if ttl is None else {"rita_ttl": str(ttl)}
    guest = {"cpu_kind": "shared", "cpus": 1} if size == "shared" else {"cpu_kind": "gpu", "cpus": 64}
    return {"id": ident, "state": state, "region": "ams", "created_at": ago(age), "config": {"guest": guest, "metadata": meta},
            "checks": [{"status": "passing"}]}


FLEET = [machine("148e00000past0", "started", 3600, ttl=900), machine("148e00000stop0", "stopped", 660, ttl=3600),
         machine("148e00000fresh", "started", 60, ttl=900), machine("148e00000gone0", "destroyed", 9999, ttl=60),
         machine("148e00000untag", "stopped", 99999)]


class Fly(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox("fly")
        self.addCleanup(self.sb.close)

    def fleet(self, machines=FLEET, extra=()):
        self.sb.rules([{"match": "^machine list ", "stdout": json.dumps(machines)}, {"match": "^volumes list ", "stdout": "[]"}] + list(extra))

    # 1 ------------------------------------------------------------------------------------
    def test_batch_plan_prints_the_command_and_price_and_creates_nothing(self):
        result = self.sb.invoke("plan", {"target": "prod", "batch": BATCH})["result"]
        self.assertEqual(result["data"]["argv"], [
            "fly", "machine", "run", "registry.example.com/batch:1", "--rm", "--restart", "no", "--vm-size", "shared-cpu-1x",
            "--region", "ams", "--metadata", "rita_ttl=900", "--name", "embed-1", "-a", "example-batch", "--", "sh", "-c", "run-batch"])
        self.assertEqual(result["data"]["vm_size"], "shared-cpu-1x")
        self.assertIsInstance(result["data"]["usd_per_hour_estimate"], float)
        self.assertTrue(result["data"]["estimate"])
        self.assertIn("estimate", result["summary"])
        self.assertEqual(self.sb.calls(), [])

    # 2 ------------------------------------------------------------------------------------
    def test_seeded_red_batch_without_a_ttl_or_without_rm_is_refused(self):
        no_ttl = {k: v for k, v in BATCH.items() if k != "ttl_seconds"}
        for batch in (no_ttl, dict(BATCH, rm=False)):
            for verb in ("plan", "apply"):
                reply = self.sb.invoke(verb, {"target": "dev", "batch": batch, "plan_hash": "x"})
                self.assertEqual(reply["error"]["code"], "forbidden", (verb, batch))
        self.assertEqual(self.sb.invoke("plan", {"target": "dev", "batch": dict(BATCH, vm_size="performance-8x")})["error"]["code"], "bound_exceeded")
        self.assertEqual(self.sb.calls(), [])

    def test_batch_apply_runs_exactly_the_planned_command(self):
        plan = self.sb.invoke("plan", {"target": "dev", "batch": BATCH})["result"]["data"]
        result = self.sb.invoke("apply", {"target": "dev", "batch": BATCH, "plan_hash": plan["plan_hash"]})["result"]
        self.assertEqual(result["state"], "ran")
        self.assertEqual(self.sb.calls()[-1]["argv"], plan["argv"][1:])
        reply = self.sb.invoke("apply", {"target": "dev", "batch": dict(BATCH, image="registry.example.com/other:2"), "plan_hash": plan["plan_hash"]})
        self.assertEqual(reply["error"]["code"], "plan_changed")
        self.assertEqual(len(self.sb.calls()), 1)

    # 3 ------------------------------------------------------------------------------------
    def test_scale_on_dev_runs_within_bounds_and_prod_needs_a_grant(self):
        self.assertEqual(self.sb.invoke("scale", {"target": "dev", "count": 2})["result"]["state"], "ran")
        self.assertEqual(self.sb.calls()[-1]["argv"], ["scale", "count", "2", "--yes", "-a", "example-batch"])
        self.assertEqual(self.sb.invoke("scale", {"target": "dev", "count": 3})["error"]["code"], "bound_exceeded")
        self.assertEqual(self.sb.invoke("scale", {"target": "dev", "vm_size": "performance-8x"})["error"]["code"], "bound_exceeded")
        self.assertEqual(self.sb.invoke("scale", {"target": "prod", "count": 1})["error"]["code"], "grant_required")
        self.assertEqual(len(self.sb.calls()), 1)

    # 4, 5 ---------------------------------------------------------------------------------
    def test_reap_plan_names_exactly_the_expired_and_the_long_stopped(self):
        self.fleet()
        data = self.sb.invoke("reap_plan", {"target": "prod"})["result"]["data"]
        self.assertEqual([(r["id"], r["why"]) for r in data["reap"]], [("148e00000past0", "past_ttl(900s)"), ("148e00000stop0", "stopped")])
        self.assertEqual(data["untagged_not_touched"], ["148e00000untag"])
        self.assertEqual(self.sb.mutations(), 0)

    def test_reap_destroys_only_machines_carrying_the_ttl_metadata(self):
        self.fleet()
        result = self.sb.invoke("reap", {"target": "dev"})["result"]
        self.assertEqual(result["data"]["destroyed"], ["148e00000past0", "148e00000stop0"])
        destroys = [call["argv"] for call in self.sb.calls() if "destroy" in call["argv"]]
        self.assertEqual(destroys, [["machine", "destroy", "148e00000past0", "--force", "-a", "example-batch"],
                                    ["machine", "destroy", "148e00000stop0", "--force", "-a", "example-batch"]])
        self.assertEqual(self.sb.invoke("reap", {"target": "prod"})["error"]["code"], "grant_required")

    def test_seeded_red_a_reaper_with_no_grace_is_refused_and_a_fresh_machine_is_safe(self):
        self.fleet()
        self.sb.targets["dev"]["ttl_grace_s"] = 0
        self.sb.write_targets()
        self.assertEqual(self.sb.invoke("reap", {"target": "dev"})["error"]["code"], "bad_target")
        self.assertFalse(any("destroy" in call["argv"] for call in self.sb.calls()))
        now = time.time()
        just_past = machine("m1", "started", 905, ttl=900)
        self.assertIsNone(fly.reason_to_reap(just_past, now, 300, 600))        # inside the grace period
        self.assertEqual(fly.reason_to_reap(just_past, now, 0, 600), "past_ttl(900s)")  # what grace 0 would have destroyed
        self.assertIsNone(fly.reason_to_reap(machine("m2", "stopped", 99999), now, 300, 600))  # no metadata: never ours
        self.assertIsNone(fly.reason_to_reap(machine("m3", "destroying", 99999, ttl=1), now, 300, 600))

    # 6 ------------------------------------------------------------------------------------
    def test_the_token_never_reaches_argv_and_the_app_is_on_every_call(self):
        self.fleet()
        plan = self.sb.invoke("plan", {"target": "dev", "config": self.sb.fly_toml})["result"]["data"]
        self.sb.invoke("apply", {"target": "dev", "config": self.sb.fly_toml, "plan_hash": plan["plan_hash"]})
        for verb in ("list", "status", "logs", "cost", "verify", "exec", "scale", "restart", "reap"):
            self.sb.invoke(verb, dict(self.sb.sample[verb], target="dev"))
        self.sb.invoke("status", {"target": "dev", "resource": "machine/148e00000fresh"})
        self.sb.grants = {"infra:dev:destroy:volume/vol_abc123"}
        self.sb.invoke("destroy", {"target": "dev", "resource": "volume/vol_abc123"})
        calls = self.sb.calls()
        self.assertGreater(len(calls), 14)
        for call in calls:
            line = " ".join(call["argv"])
            self.assertNotIn("fm2_TEST_TOKEN", line)
            self.assertNotIn(SECRET_TOKEN, line)
            self.assertIn("FLY_API_TOKEN", call["env"], line)
            self.assertIn("-a example-batch", line)
            self.assertNotIn("apps destroy", line)
            self.assertFalse(any(a in ("--access-token", "-t") for a in call["argv"]), line)

    # 7 ------------------------------------------------------------------------------------
    def test_cost_with_an_unknown_size_is_errored_not_zero(self):
        self.fleet([machine("148e00000fresh", "started", 3600, ttl=900), machine("148e00000weird", "started", 60, size="gpu")])
        result = self.sb.invoke("cost", {"target": "dev"})["result"]
        self.assertEqual(result["state"], "errored")
        self.assertIn("148e00000weird", result["summary"])
        self.fleet([machine("148e00000fresh", "started", 3600, ttl=900), machine("148e00000stop0", "stopped", 60)])
        result = self.sb.invoke("cost", {"target": "dev"})["result"]
        self.assertEqual(result["state"], "ran")
        self.assertTrue(result["data"]["estimate"])
        self.assertEqual(result["data"]["usd_per_hour"], fly.load_prices()["usd_per_hour"]["shared-cpu-1x"])

    # the rest -----------------------------------------------------------------------------
    def test_deploy_plan_compares_config_and_apply_refuses_an_edited_file(self):
        result = self.sb.invoke("plan", {"target": "dev", "config": self.sb.fly_toml})["result"]
        self.assertEqual((result["state"], result["data"]["changes"]), ("ran", ["primary_region"]))
        self.assertEqual(self.sb.mutations(), 0)
        with open(self.sb.fly_toml, "a") as f:
            f.write('kill_signal = "SIGTERM"\n')
        reply = self.sb.invoke("apply", {"target": "dev", "config": self.sb.fly_toml, "plan_hash": result["data"]["plan_hash"]})
        self.assertEqual(reply["error"]["code"], "plan_changed")
        self.assertFalse(any("deploy" in call["argv"] for call in self.sb.calls()))

    def test_a_fly_toml_for_another_app_is_refused(self):
        with open(self.sb.fly_toml, "w") as f:
            f.write('app = "someone-elses-app"\n')
        self.assertEqual(self.sb.invoke("plan", {"target": "dev", "config": self.sb.fly_toml})["error"]["code"], "forbidden")

    def test_destroy_is_a_machine_or_a_volume_never_the_app(self):
        self.sb.grants = {"infra:dev:destroy:app/example-batch"}
        self.assertEqual(self.sb.invoke("destroy", {"target": "dev", "resource": "app/example-batch"})["error"]["code"], "forbidden")
        self.assertEqual(self.sb.calls(), [])

    def test_exec_quotes_the_argv_into_one_argument(self):
        self.sb.invoke("exec", {"target": "dev", "resource": "machine/148e00000fresh", "argv": ["sh", "-c", "echo a; echo 'b c'"]})
        argv = self.sb.calls()[-1]["argv"]
        self.assertEqual(argv[:3], ["machine", "exec", "148e00000fresh"])
        self.assertEqual(argv[3], "sh -c 'echo a; echo '\"'\"'b c'\"'\"''")

    def test_a_missing_fly_binary_is_errored_and_names_the_fix(self):
        self.sb.targets["dev"]["fly"] = "fly-that-is-not-installed"
        self.sb.write_targets()
        result = self.sb.invoke("list", {"target": "dev"})["result"]
        self.assertEqual((result["state"], result["exit"]), ("errored", 127))
        self.assertIn("install flyctl", result["summary"])

    def test_verify_fails_when_a_machine_is_not_passing(self):
        bad = machine("148e00000fresh", "started", 60, ttl=900)
        bad["checks"] = [{"status": "critical"}]
        self.fleet([bad])
        self.assertEqual(self.sb.invoke("verify", {"target": "dev"})["result"]["state"], "errored")

    def test_the_price_table_is_dated_and_marked_unverified(self):
        prices = fly.load_prices()
        datetime.date.fromisoformat(prices["as_of"])
        self.assertIn("UNVERIFIED", prices["source"])

    def test_the_skill_fits_its_declared_context_budget(self):
        with open(os.path.join(HERE, "..", "skill", "SKILL.md")) as f:
            text = f.read()
        self.assertLessEqual(-(-len(text) // 4), self.sb.manifest()["cost"]["context_tokens"])
        self.assertGreater(len(text), 1500)
        for word in ("plan", "apply", "destroy", "reap", "grant"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
