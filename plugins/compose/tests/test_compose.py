"""The compose provider against a fake `docker` that records argv. These pin the command lines the module builds."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "tests", "e2e", "scenarios-infra")))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
from harness import COMPOSE_PS, COMPOSE_RENDER, Sandbox  # noqa: E402

import provider as compose  # noqa: E402

FORBIDDEN_WORDS = ("down", "-v", "--volumes", "--remove-orphans", "prune", "kill")


class Compose(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox("compose")
        self.addCleanup(self.sb.close)
        self.file = os.path.join(self.sb.compose_dir, "compose.yaml")

    def ok(self, action, args):
        reply = self.sb.invoke(action, args)
        self.assertIn("result", reply, reply)
        return reply["result"]

    def test_plan_renders_and_reads_and_changes_nothing(self):
        result = self.ok("plan", {"target": "prod", "dir": self.sb.compose_dir})
        self.assertEqual(result["data"]["plan_hash"], compose.c.digest(COMPOSE_RENDER))
        self.assertEqual(result["data"]["services"], ["console", "daemon"])
        self.assertEqual(result["data"]["flags"], [])
        self.assertEqual(self.sb.argvs(), [f"compose -p rita-test -f {self.file} config", "compose -p rita-test ps --all --format json",
                                           f"compose -p rita-test -f {self.file} config --services"])
        self.assertEqual(self.sb.mutations(), 0)

    def test_apply_brings_the_project_up_and_waits_for_health(self):
        self.sb.grants = {"infra:prod"}
        result = self.ok("apply", {"target": "prod", "dir": self.sb.compose_dir, "plan_hash": compose.c.digest(COMPOSE_RENDER)})
        self.assertEqual(result["state"], "ran")
        self.assertEqual(self.sb.argvs()[-1], f"compose -p rita-test -f {self.file} up -d --wait --wait-timeout 10")

    def test_apply_reports_a_failed_start_as_errored(self):
        self.sb.grants = {"infra:prod"}
        self.sb.compose_rules(extra=[{"match": " up -d ", "exit": 1, "stderr": "container rita-daemon-1 is unhealthy\n"}])
        result = self.ok("apply", {"target": "prod", "dir": self.sb.compose_dir, "plan_hash": compose.c.digest(COMPOSE_RENDER)})
        self.assertEqual((result["state"], result["exit"]), ("errored", 1))
        self.assertIn("unhealthy", result["summary"])

    def test_seeded_red_a_compose_file_that_publishes_a_port_or_asks_for_privilege_is_flagged_and_not_applied(self):
        for bad, flag in (("    ports:\n      - 7482:7482\n", "published port"), ("    privileged: true\n", "privileged"),
                          ("    cap_add:\n      - NET_ADMIN\n", "added capability"),
                          ("    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n", "docker socket")):
            render = COMPOSE_RENDER + bad
            self.sb.compose_rules(render=render)
            self.sb.grants = {"infra:prod"}
            plan = self.ok("plan", {"target": "prod", "dir": self.sb.compose_dir})
            self.assertEqual(plan["data"]["flags"], [flag])
            reply = self.sb.invoke("apply", {"target": "prod", "dir": self.sb.compose_dir, "plan_hash": plan["data"]["plan_hash"]})
            self.assertEqual(reply["error"]["code"], "forbidden", reply)
            self.assertIn(flag, reply["error"]["message"])
        self.assertEqual(self.sb.mutations(), 0)
        self.assertEqual(compose.flags_of(COMPOSE_RENDER), [])

    def test_every_call_names_the_project_and_no_call_ever_removes_volumes(self):
        self.sb.grants = {"infra:prod", "infra:prod:destroy:service/daemon"}
        for verb, args in self.sb.sample.items():
            args = dict(args, target="prod")
            if verb == "apply":
                args["plan_hash"] = compose.c.digest(COMPOSE_RENDER)
            self.sb.invoke(verb, args)
        calls = self.sb.calls()
        self.assertGreater(len(calls), 10)
        for call in calls:
            self.assertEqual(call["argv"][:3], ["compose", "-p", "rita-test"], call)
            self.assertFalse(set(call["argv"]) & set(FORBIDDEN_WORDS), call)
        self.assertIn("compose -p rita-test rm --stop --force daemon", self.sb.argvs())
        self.assertIn("compose -p rita-test exec -T daemon true", self.sb.argvs())

    def test_a_target_without_a_project_is_refused_before_docker_runs(self):
        del self.sb.targets["prod"]["project"]
        self.assertEqual(self.sb.invoke("list", {"target": "prod"})["error"]["code"], "bad_target")
        self.assertEqual(self.sb.calls(), [])

    def test_only_services_can_be_named(self):
        self.sb.grants = {"infra:prod"}
        for resource in ("volume/rita-state", "network/default", "service/Bad;name"):
            reply = self.sb.invoke("restart", {"target": "prod", "resource": resource})
            self.assertIn(reply["error"]["code"], ("forbidden", "bad_args"), reply)
        self.assertEqual(self.sb.calls(), [])

    def test_scale_stops_or_starts_and_refuses_more_than_one(self):
        self.sb.grants = {"infra:prod"}
        self.ok("scale", {"target": "prod", "resource": "service/console", "replicas": 0})
        self.ok("scale", {"target": "prod", "resource": "service/console", "replicas": 1})
        self.assertEqual(self.sb.argvs(), ["compose -p rita-test stop console", "compose -p rita-test start console"])
        self.assertEqual(self.sb.invoke("scale", {"target": "prod", "resource": "service/console", "replicas": 2})["error"]["code"], "bound_exceeded")

    def test_status_and_verify_report_an_unhealthy_service_as_errored(self):
        self.assertEqual(self.ok("status", {"target": "prod", "resource": "service/daemon"})["state"], "ran")
        self.assertEqual(self.ok("verify", {"target": "prod"})["state"], "ran")
        self.sb.compose_rules(ps=COMPOSE_PS.replace('"healthy"', '"unhealthy"', 1))
        self.assertEqual(self.ok("verify", {"target": "prod"})["state"], "errored")
        self.sb.compose_rules(ps="")
        self.assertEqual(self.ok("verify", {"target": "prod"})["state"], "errored")
        self.assertEqual(self.ok("status", {"target": "prod", "resource": "service/daemon"})["state"], "errored")

    def test_verify_with_no_registered_checks_is_errored_and_an_http_check_must_be_loopback(self):
        self.sb.targets["prod"]["verify"] = []
        self.assertEqual(self.ok("verify", {"target": "prod"})["state"], "errored")
        self.sb.targets["prod"]["verify"] = [{"kind": "http", "url": "http://example.com/healthz"}]
        result = self.ok("verify", {"target": "prod"})
        self.assertEqual(result["state"], "errored")
        self.assertIn("127.0.0.1", result["data"]["checks"][0]["output"])

    def test_cost_is_never_reported_as_zero(self):
        self.assertEqual(self.ok("cost", {"target": "prod"})["state"], "errored")

    def test_a_missing_docker_binary_is_errored_with_a_fix(self):
        self.sb.targets["prod"]["docker"] = "/nonexistent/docker"
        result = self.ok("list", {"target": "prod"})
        self.assertEqual((result["state"], result["exit"]), ("errored", 127))
        self.assertIn("docker compose version", result["summary"])

    def test_ps_output_is_read_as_an_array_or_as_lines(self):
        rows = [{"Service": "a"}, {"Service": "b"}]
        import json
        self.assertEqual(compose.parse_ps(json.dumps(rows)), rows)
        self.assertEqual(compose.parse_ps("\n".join(json.dumps(r) for r in rows)), rows)
        self.assertEqual(compose.parse_ps(""), [])


if __name__ == "__main__":
    unittest.main()
