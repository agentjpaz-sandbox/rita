"""The scratch-pod runner against the fake kubectl: exit codes, limits, and cleanup that always runs."""
import base64
import io
import json
import os
import sys
import tarfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "..", "tests", "e2e", "scenarios-infra")))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..")))
from harness import Sandbox  # noqa: E402

import runner  # noqa: E402


def pod(phase="Running", ci=None, reason=None, waiting=None):
    status = {"phase": phase}
    if reason:
        status["reason"] = reason
    if ci is not None:
        status["containerStatuses"] = [{"name": "ci", "state": {"terminated": {"exitCode": ci}}}]
    if waiting:
        status["initContainerStatuses"] = [{"name": "unpack", "state": {"waiting": {"reason": waiting}}}]
    return json.dumps({"status": status})


class Runner(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox("k3s")
        self.addCleanup(self.sb.close)
        self.src = self.sb.path("src")
        os.makedirs(os.path.join(self.src, ".git"))
        os.makedirs(os.path.join(self.src, ".ssh"))
        for name, body in (("Makefile", "ci:\n\ttrue\n"), (".git/config", "x"), (".ssh/id_ed25519", "PRIVATE")):
            with open(os.path.join(self.src, name), "w") as f:
                f.write(body)
        os.chmod(os.path.join(self.src, "Makefile"), 0o4755)

    def run_pod(self, **extra):
        args = {"target": "dev", "image": "ci:1", "argv": ["make", "ci"], "source_dir": self.src, "timeout_seconds": 5}
        args.update(extra)
        return self.sb.invoke("run", args)

    def kinds(self):
        return [next(a for a in call["argv"][5:] if not a.startswith("-")) for call in self.sb.calls()]

    def test_exit_zero_returns_zero_and_removes_pod_and_configmap(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod(), "times": 2}, {"match": " get pod ", "stdout": pod("Succeeded", ci=0)},
                       {"match": " logs ", "stdout": "ok\n"}])
        result = self.run_pod()["result"]
        self.assertEqual((result["state"], result["exit"], result["data"]["cleaned"]), ("ran", 0, True))
        self.assertEqual(result["data"]["log_tail"], "ok\n")
        self.assertEqual(self.kinds(), ["create", "get", "get", "get", "logs", "delete"])
        name = result["data"]["pod"]
        delete = self.sb.calls()[-1]["argv"]
        self.assertEqual(delete[5:], ["delete", f"pod/{name}", f"configmap/{name}", "--ignore-not-found=true", "--wait=false"])
        self.assertEqual(self.sb.calls()[0]["argv"][:5], ["--context", "test-ctx", "--request-timeout=10s", "-n", "scratch"])
        self.assertIn("--limit-bytes=16384", self.sb.calls()[-2]["argv"])

    def test_the_command_exit_code_is_the_result(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod("Failed", ci=3)}])
        result = self.run_pod()["result"]
        self.assertEqual((result["state"], result["exit"]), ("errored", 3))
        self.assertEqual(self.kinds()[-1], "delete")

    def test_past_the_deadline_is_124(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod("Failed", reason="DeadlineExceeded")}])
        self.assertEqual(self.run_pod()["result"]["exit"], 124)
        self.sb.rules([{"match": " get pod ", "stdout": pod()}])  # never finishes: the runner's own clock ends it
        result = self.run_pod(timeout_seconds=1)["result"]
        self.assertEqual(result["exit"], 124)
        self.assertEqual(self.kinds()[-1], "delete")

    def test_an_image_that_is_not_on_the_node_fails_and_names_it(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod("Pending", waiting="ErrImageNeverPull")}])
        result = self.run_pod(image="missing:9")["result"]
        self.assertEqual(result["state"], "errored")
        self.assertIn("missing:9", result["data"]["log_tail"])
        self.assertEqual(self.kinds()[-1], "delete")

    def test_an_oversized_snapshot_is_refused_before_any_kubectl_call(self):
        with open(os.path.join(self.src, "big.bin"), "wb") as f:
            f.write(os.urandom(600 * 1024))
        reply = self.run_pod()
        self.assertEqual(reply["error"]["code"], "bad_args")
        self.assertIn("512 KiB", reply["error"]["message"])
        self.assertEqual(self.sb.calls(), [])

    def test_seeded_red_a_cleanup_failure_after_exit_zero_is_exit_two(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod("Succeeded", ci=0)}, {"match": " delete ", "exit": 1, "stderr": "forbidden\n"}])
        result = self.run_pod()["result"]
        self.assertEqual((result["state"], result["exit"], result["data"]["cleaned"]), ("errored", 2, False))
        self.assertIn("scratch cleanup failed", result["data"]["log_tail"])

    def test_a_log_failure_after_exit_zero_is_exit_two_and_cleanup_still_runs(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod("Succeeded", ci=0)}, {"match": " logs ", "exit": 1}])
        result = self.run_pod()["result"]
        self.assertEqual(result["exit"], 2)
        self.assertEqual(self.kinds()[-1], "delete")

    def test_a_failed_create_still_cleans_up(self):
        self.sb.rules([{"match": " create ", "exit": 1, "stderr": "quota exceeded\n"}])
        result = self.run_pod()["result"]
        self.assertEqual(result["exit"], 2)
        self.assertEqual(self.kinds(), ["create", "logs", "delete"])

    def test_a_pod_that_ends_without_an_exit_code_is_an_error_not_a_pass(self):
        self.sb.rules([{"match": " get pod ", "stdout": pod("Succeeded")}])
        self.assertEqual(self.run_pod()["result"]["exit"], 2)

    def test_limits_and_arguments(self):
        self.assertEqual(self.run_pod(timeout_seconds=1801)["error"]["code"], "bad_args")
        self.assertEqual(self.run_pod(argv="make ci")["error"]["code"], "bad_args")
        del self.sb.targets["dev"]["scratch_namespace"]
        self.sb.write_targets()
        self.assertEqual(self.run_pod()["error"]["code"], "bad_target")
        self.assertEqual(self.sb.calls(), [])

    def test_the_pod_is_locked_down(self):
        spec = runner.render_spec("n", "scratch", "ci:1", ["make", "ci"], self.src, 60)
        cm, p = spec["items"]
        s = p["spec"]
        self.assertTrue(cm["immutable"])
        self.assertEqual((s["automountServiceAccountToken"], s["enableServiceLinks"], s["hostNetwork"], s["hostPID"], s["hostIPC"]), (False,) * 5)
        self.assertEqual((s["restartPolicy"], s["activeDeadlineSeconds"]), ("Never", 60))
        for container in s["initContainers"] + s["containers"]:
            sc = container["securityContext"]
            self.assertEqual(container["imagePullPolicy"], "Never")
            self.assertEqual((sc["runAsNonRoot"], sc["allowPrivilegeEscalation"], sc["readOnlyRootFilesystem"]), (True, False, True))
            self.assertEqual(sc["capabilities"], {"drop": ["ALL"]})
        self.assertFalse(any("hostPath" in v or "secret" in v for v in s["volumes"]))

    def test_the_snapshot_leaves_credentials_out_and_strips_setuid(self):
        blob = base64.b64decode(runner.archive_source(self.src))
        with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
            members = {m.name: m for m in tar.getmembers()}
        self.assertEqual(sorted(members), ["Makefile"])
        self.assertEqual((members["Makefile"].mode, members["Makefile"].uid, members["Makefile"].gid), (0o755, 1000, 1000))


if __name__ == "__main__":
    unittest.main()
