"""The k3s provider against a fake kubectl that records argv and replays canned output."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "tests", "e2e", "scenarios-infra")))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
from harness import GET_JSON, KUSTOMIZE_RENDER, Sandbox  # noqa: E402

import infra_contract as c  # noqa: E402
import provider as k3s  # noqa: E402

BASE_RULES = [
    {"match": r"^kustomize ", "stdout": KUSTOMIZE_RENDER},
    {"match": r" top pod", "stdout": "web-abc 1m 10Mi\n"},
    {"match": r" get .*-o json", "stdout": GET_JSON},
]


class K3s(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox("k3s")
        self.addCleanup(self.sb.close)

    def plan(self, target="dev"):
        return self.sb.invoke("plan", {"target": target, "dir": self.sb.kustomize_dir})

    # every call ---------------------------------------------------------------------------
    def test_every_cluster_call_names_the_context_and_never_the_credential(self):
        plan_hash = self.plan()["result"]["data"]["plan_hash"]
        self.sb.invoke("apply", {"target": "dev", "dir": self.sb.kustomize_dir, "plan_hash": plan_hash})
        for verb in ("list", "status", "logs", "cost", "verify", "exec", "scale", "restart"):
            self.sb.invoke(verb, dict(self.sb.sample[verb], target="dev"))
        self.sb.grants = {"infra:dev:destroy:deployment/web"}
        self.sb.invoke("destroy", {"target": "dev", "resource": "deployment/web"})
        calls = self.sb.calls()
        self.assertGreater(len(calls), 15)
        for call in calls:
            line = " ".join(call["argv"])
            if call["argv"][0] == "kustomize":  # client-side render, no cluster
                continue
            self.assertEqual(call["argv"][:2], ["--context", "test-ctx"], line)
            self.assertRegex(call["argv"][2], r"^--request-timeout=\d+s$", line)
            self.assertIn("KUBECONFIG", call["env"], line)
            self.assertEqual(call["kubeconfig_mode"], "0o600", line)
            self.assertNotIn("kubeconfig", line.lower())
            self.assertNotIn("KUBE_TEST_SECRET", line)
            for banned in ("--all", "--prune", "--force", "-it", "--token", "-A", "--all-namespaces"):
                self.assertNotIn(banned, call["argv"], line)
            self.assertFalse(any(a in ("-l", "--selector") for a in call["argv"]), line)

    def test_logs_are_bounded(self):
        self.sb.invoke("logs", {"target": "dev", "resource": "deployment/web", "container": "web", "tail": 50, "since": "15m"})
        line = self.sb.argvs()[-1]
        self.assertIn("logs deployment/web -c web --tail=50 --since=15m --limit-bytes=65536", line)
        self.assertEqual(self.sb.invoke("logs", {"target": "dev", "resource": "deployment/web", "tail": 501})["error"]["code"], "bad_args")
        self.assertEqual(self.sb.invoke("logs", {"target": "dev", "resource": "deployment/web", "since": "forever"})["error"]["code"], "bad_args")

    # plan / apply -------------------------------------------------------------------------
    def test_plan_reads_the_three_diff_exit_codes(self):
        for code, state in ((0, "clean"), (1, "ran"), (2, "errored")):
            self.sb.rules(BASE_RULES + [{"match": " diff ", "exit": code, "stderr": "boom" if code == 2 else ""}])
            result = self.plan()["result"]
            self.assertEqual(result["state"], state, f"diff exit {code}")
        self.assertTrue(any("diff --server-side --field-manager=rita -f -" in a for a in self.sb.argvs()))
        self.assertTrue(any("apply --dry-run=server --server-side --field-manager=rita -f -" in a for a in self.sb.argvs()))

    def test_plan_feeds_the_render_on_stdin_and_hashes_it(self):
        result = self.plan()["result"]
        self.assertEqual(result["data"]["plan_hash"], c.digest(KUSTOMIZE_RENDER))
        diff_call = [call for call in self.sb.calls() if "diff" in call["argv"]][0]
        self.assertEqual(diff_call["stdin_sha256"], c.digest(KUSTOMIZE_RENDER))
        self.assertEqual(result["data"]["objects"], ["ConfigMap/app-config", "Deployment/web"])

    def test_plan_falls_back_to_a_client_dry_run_when_the_plan_creates_its_namespace(self):
        render = "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: app\n---\n" + KUSTOMIZE_RENDER
        self.sb.rules([{"match": "^kustomize ", "stdout": render},
                       {"match": " diff ", "exit": 2, "stderr": 'Error from server (NotFound): namespaces "app" not found\n'}])
        result = self.plan()["result"]
        self.assertEqual((result["state"], result["data"]["first_apply"], result["data"]["dry_run"]), ("ran", True, "client"))
        self.assertTrue(any("apply --dry-run=client -f -" in a for a in self.sb.argvs()))

    def test_plan_flags_public_exposure_and_apply_refuses_it(self):
        render = KUSTOMIZE_RENDER + "---\napiVersion: v1\nkind: Service\nmetadata:\n  name: web\n  namespace: app\nspec:\n  type: LoadBalancer\n" \
            "---\napiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata:\n  name: web\n  namespace: app\n"
        self.sb.rules([{"match": "^kustomize ", "stdout": render}, {"match": " diff ", "exit": 1}])
        result = self.plan()["result"]
        self.assertEqual(result["data"]["flags"], ["Ingress", "LoadBalancer"])
        before = len(self.sb.calls())
        reply = self.sb.invoke("apply", {"target": "dev", "dir": self.sb.kustomize_dir, "plan_hash": result["data"]["plan_hash"]})
        self.assertEqual(reply["error"]["code"], "forbidden")
        self.assertEqual([call["argv"][0] for call in self.sb.calls()[before:]], ["kustomize"])

    def test_seeded_red_apply_refuses_when_the_render_changed_after_the_plan(self):
        plan_hash = self.plan()["result"]["data"]["plan_hash"]
        self.sb.rules([{"match": "^kustomize ", "stdout": KUSTOMIZE_RENDER.replace("replicas: 1", "replicas: 3")}])
        before = len(self.sb.calls())
        reply = self.sb.invoke("apply", {"target": "dev", "dir": self.sb.kustomize_dir, "plan_hash": plan_hash})
        self.assertEqual(reply["error"]["code"], "plan_changed")
        self.assertIn("plan changed", reply["error"]["message"])
        self.assertFalse(any("apply" in call["argv"] for call in self.sb.calls()[before:]))

    def test_apply_is_server_side_then_waits_for_the_rollout(self):
        plan_hash = self.plan()["result"]["data"]["plan_hash"]
        result = self.sb.invoke("apply", {"target": "dev", "dir": self.sb.kustomize_dir, "plan_hash": plan_hash})["result"]
        self.assertEqual(result["state"], "ran")
        tail = self.sb.argvs()[-2:]
        self.assertIn("apply --server-side --field-manager=rita -f -", tail[0])
        self.assertIn("-n app rollout status deployment/web --timeout=10s", tail[1])

    def test_seeded_red_a_failed_rollout_is_errored_even_though_apply_exited_zero(self):
        plan_hash = self.plan()["result"]["data"]["plan_hash"]
        self.sb.rules(BASE_RULES + [{"match": "rollout status", "exit": 1, "stderr": "error: timed out waiting for the condition\n"}])
        result = self.sb.invoke("apply", {"target": "dev", "dir": self.sb.kustomize_dir, "plan_hash": plan_hash})["result"]
        self.assertEqual(result["state"], "errored")
        self.assertNotEqual(result["exit"], 0)

    def test_a_failed_apply_is_errored_and_skips_the_rollout(self):
        plan_hash = self.plan()["result"]["data"]["plan_hash"]
        self.sb.rules(BASE_RULES + [{"match": r" apply --server-side", "exit": 1, "stderr": "connection refused\n"}])
        result = self.sb.invoke("apply", {"target": "dev", "dir": self.sb.kustomize_dir, "plan_hash": plan_hash})["result"]
        self.assertEqual(result["state"], "errored")
        self.assertFalse(any("rollout" in a for a in self.sb.argvs()))

    def test_a_render_outside_the_namespace_allowlist_is_refused(self):
        self.sb.rules([{"match": "^kustomize ", "stdout": KUSTOMIZE_RENDER.replace("namespace: app", "namespace: kube-system")}])
        self.assertEqual(self.plan()["error"]["code"], "forbidden")
        self.assertEqual(len(self.sb.calls()), 1)

    # bounded writes -----------------------------------------------------------------------
    def test_scale_is_bounded_before_any_call(self):
        reply = self.sb.invoke("scale", {"target": "dev", "resource": "deployment/web", "replicas": 2})
        self.assertEqual(reply["error"]["code"], "bound_exceeded")
        self.assertEqual(self.sb.calls(), [])
        self.sb.invoke("scale", {"target": "dev", "resource": "deployment/web", "replicas": 1})
        self.assertIn("-n app scale deployment/web --replicas=1", self.sb.argvs()[-1])

    def test_destroy_is_one_exact_resource_never_a_namespace(self):
        self.sb.grants = {"infra:dev:destroy:namespace/app", "infra:dev:destroy:deployment/all", "infra:dev:destroy:deployment/web"}
        self.assertEqual(self.sb.invoke("destroy", {"target": "dev", "resource": "namespace/app"})["error"]["code"], "forbidden")
        self.assertEqual(self.sb.invoke("destroy", {"target": "dev", "resource": "deployment/all"})["error"]["code"], "forbidden")
        self.assertEqual(self.sb.calls(), [])
        self.sb.invoke("destroy", {"target": "dev", "resource": "deployment/web"})
        self.assertTrue(self.sb.argvs()[-1].endswith("-n app delete deployment/web --wait=false"))

    def test_exec_takes_an_argv_array_after_a_double_dash(self):
        self.assertEqual(self.sb.invoke("exec", {"target": "dev", "resource": "deployment/web", "argv": "rm -rf /"})["error"]["code"], "bad_args")
        self.sb.invoke("exec", {"target": "dev", "resource": "deployment/web", "container": "web", "argv": ["sh", "-c", "echo a; echo b"]})
        self.assertEqual(self.sb.calls()[-1]["argv"][5:], ["exec", "deployment/web", "-c", "web", "--", "sh", "-c", "echo a; echo b"])

    def test_a_namespace_off_the_allowlist_is_refused(self):
        reply = self.sb.invoke("list", {"target": "dev", "namespace": "kube-system"})
        self.assertEqual(reply["error"]["code"], "forbidden")
        self.assertEqual(self.sb.calls(), [])

    # honest failures ----------------------------------------------------------------------
    def test_a_missing_kubectl_is_errored_and_names_the_fix(self):
        self.sb.targets["dev"]["kubectl"] = "kubectl-that-is-not-installed"
        self.sb.write_targets()
        result = self.sb.invoke("list", {"target": "dev"})["result"]
        self.assertEqual((result["state"], result["exit"]), ("errored", 127))
        self.assertIn("Fix: install kubectl", result["summary"])

    def test_cost_without_metrics_is_errored_not_zero(self):
        self.sb.rules([{"match": " top pod", "exit": 1, "stderr": "error: Metrics API not available\n"}, {"match": " get ", "stdout": GET_JSON}])
        result = self.sb.invoke("cost", {"target": "dev"})["result"]
        self.assertEqual(result["state"], "errored")
        ok = Sandbox("k3s")
        self.addCleanup(ok.close)
        data = ok.invoke("cost", {"target": "dev"})["result"]["data"]
        self.assertEqual((data["pods"], data["usd"]), ([{"pod": "web-abc", "cpu": "1m", "memory": "10Mi"}], None))

    def test_status_of_a_stuck_rollout_is_errored(self):
        self.sb.rules(BASE_RULES + [{"match": "rollout status", "exit": 1, "stdout": "Waiting for deployment\n"}])
        self.assertEqual(self.sb.invoke("status", {"target": "dev", "resource": "deployment/web"})["result"]["state"], "errored")

    def test_verify_runs_registered_checks_and_reads_each_exit_code(self):
        self.sb.targets["dev"]["verify"] = [
            {"name": "rollout", "kind": "rollout", "resource": "deployment/web"},
            {"name": "health", "kind": "exec", "resource": "deployment/web", "argv": ["rita", "health"]},
            {"name": "not-public", "kind": "no_public_exposure"}]
        self.sb.write_targets()
        self.assertEqual(self.sb.invoke("verify", {"target": "dev"})["result"]["state"], "ran")
        self.sb.rules(BASE_RULES + [{"match": " exec ", "exit": 1}])
        result = self.sb.invoke("verify", {"target": "dev"})["result"]
        self.assertEqual(result["state"], "errored")
        self.assertEqual([chk["exit"] for chk in result["data"]["checks"]], [0, 1, 0])
        public = json.dumps({"items": [{"kind": "Service", "metadata": {"name": "web"}, "spec": {"type": "LoadBalancer"}}]})
        self.sb.rules([{"match": "get service,ingress", "stdout": public}])
        self.assertEqual(self.sb.invoke("verify", {"target": "dev"})["result"]["data"]["checks"][2]["exit"], 1)

    def test_verify_with_nothing_registered_is_errored(self):
        self.sb.targets["dev"]["verify"] = []
        self.sb.write_targets()
        self.assertEqual(self.sb.invoke("verify", {"target": "dev"})["result"]["state"], "errored")

    # credentials --------------------------------------------------------------------------
    def test_a_credential_handle_becomes_a_0600_file_that_is_removed(self):
        seen = {}

        def api(verb, args):
            seen.setdefault("calls", []).append((verb, args))
            return {"handle": "secret://kubeconfig:lab", "available": True} if verb == "secrets.handle" else "apiVersion: v1\n"

        p = k3s.K3sProvider()
        p.api = api
        with p._kube({"name": "t", "context": "ctx", "credential": "kubeconfig:lab"}) as env:
            path = env["KUBECONFIG"]
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(path))
        self.assertEqual([v for v, _ in seen["calls"]], ["secrets.handle", "secrets.reveal"])

    def test_a_target_without_a_context_is_refused(self):
        del self.sb.targets["dev"]["context"]
        self.sb.write_targets()
        self.assertEqual(self.sb.invoke("list", {"target": "dev"})["error"]["code"], "bad_target")

    # pure functions -----------------------------------------------------------------------
    def test_public_flags(self):
        self.assertEqual(k3s.public_flags(KUSTOMIZE_RENDER), [])
        self.assertEqual(k3s.public_flags("kind: Service\nspec:\n  type: NodePort\n"), ["NodePort"])
        self.assertEqual(k3s.public_flags("spec:\n  hostNetwork: true\n  containers:\n  - securityContext:\n      privileged: true\n"), ["hostNetwork", "privileged"])
        self.assertEqual(k3s.public_flags("kind: Service\nspec:\n  type: ClusterIP\n"), [])

    def test_the_skill_fits_its_declared_context_budget(self):
        with open(os.path.join(HERE, "..", "skill", "SKILL.md")) as f:
            text = f.read()
        budget = self.sb.manifest()["cost"]["context_tokens"]
        self.assertLessEqual(-(-len(text) // 4), budget)
        self.assertGreater(len(text), 1500)
        for verb in ("plan", "apply", "destroy", "verify", "grant"):
            self.assertIn(verb, text)


if __name__ == "__main__":
    unittest.main()
