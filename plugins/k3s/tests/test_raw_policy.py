"""The raw-kubectl rule in policy/raw-kubectl.json (the plugin layer, loaded whenever this provider is
enabled): writes are stopped and pointed at the provider's verbs, reads go through. The engine
matches the rule against each simple command (`argv`); these inputs are single commands, so Python's
`re` sees what the engine sees. The scenarios in scenarios/ run the same rule through the engine."""
import json
import pathlib
import re
import unittest

RULE = json.loads((pathlib.Path(__file__).resolve().parents[1] / "policy/raw-kubectl.json").read_text())["rules"][0]
PATTERN = re.compile(RULE["pattern"])

BLOCKED = [
    'kubectl apply -f web.yaml',
    'kubectl --context lab -n app delete pod web-1',
    'kubectl -n=app scale deploy/web --replicas=3',
    'kubectl rollout restart deploy/web',
    'kubectl exec -it web-1 -- sh',
    'k3s kubectl create ns x',
    'kubectl --insecure-skip-tls-verify patch deploy web -p {}',
    'kubectl edit cm/x',
    'kubectl drain node-1',
]
ALLOWED = [
    'kubectl get pods',
    'kubectl -n app describe pod web-1',
    'kubectl logs deploy/apply',
    'kubectl rollout status deploy/web',
    'kubectl diff -f web.yaml',
    'kubectl get configmap delete',
    'kubectl kustomize overlays/local',
    'kubectl version',
    'kubectlx apply',
]


class RawPolicy(unittest.TestCase):
    def test_writes_are_blocked(self):
        for argv in BLOCKED:
            self.assertTrue(PATTERN.search(argv), argv)

    def test_reads_go_through(self):
        for argv in ALLOWED:
            self.assertFalse(PATTERN.search(argv), argv)

    def test_the_denial_names_the_fix(self):
        self.assertEqual((RULE["decision"], RULE["grant"]), ("deny", "raw-kubectl"))
        self.assertIn("rita plugin invoke k3s", RULE["reason"])


if __name__ == "__main__":
    unittest.main()
