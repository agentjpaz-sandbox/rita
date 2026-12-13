"""Static checks on deploy/: nothing public, loopback only, hardened. No cluster, no docker, no YAML library."""
import os
import re
import tempfile
import unittest

DEPLOY = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

PUBLIC = (
    ("Ingress", re.compile(r"^\s*kind:\s*[\"']?(Ingress|IngressRoute|IngressRouteTCP|Gateway|HTTPRoute)[\"']?\s*(#.*)?$", re.M)),
    ("LoadBalancer", re.compile(r"^\s*type:\s*[\"']?LoadBalancer[\"']?\s*(#.*)?$", re.M)),
    ("NodePort", re.compile(r"^\s*type:\s*[\"']?NodePort[\"']?\s*(#.*)?$", re.M)),
    ("hostNetwork", re.compile(r"^\s*hostNetwork:\s*true\s*(#.*)?$", re.M)),
    ("hostPort", re.compile(r"^\s*-?\s*hostPort:\s*\d+", re.M)),
    ("inline type", re.compile(r"\{[^}\n]*\btype:\s*[\"']?(LoadBalancer|NodePort)\b")),
)


def yaml_files(root):
    for directory, _, files in os.walk(root):
        for name in sorted(files):
            if name.endswith((".yaml", ".yml")):
                yield os.path.join(directory, name)


def public_exposure(root):
    """[(file, what)] for every manifest under root that would expose something publicly."""
    found = []
    for path in yaml_files(root):
        with open(path) as f:
            text = f.read()
        found += [(os.path.relpath(path, root), what) for what, pattern in PUBLIC if pattern.search(text)]
    return found


def read(*parts):
    with open(os.path.join(DEPLOY, *parts)) as f:
        return f.read()


def code_of(*parts):
    """The file without its comment lines."""
    return "\n".join(line for line in read(*parts).splitlines() if not line.lstrip().startswith("#")) + "\n"


class K3sManifests(unittest.TestCase):
    def test_no_ingress_and_no_loadbalancer_anywhere(self):
        self.assertEqual(public_exposure(os.path.join(DEPLOY, "k3s")), [])

    def test_seeded_red_the_check_catches_an_ingress_and_a_loadbalancer(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "base"))
            samples = {
                "ingress.yaml": "apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata:\n  name: rita\n",
                "lb.yaml": "apiVersion: v1\nkind: Service\nmetadata:\n  name: rita\nspec:\n  type: LoadBalancer\n",
                "nodeport.yaml": "kind: Service\nspec: {type: NodePort, ports: []}\n",
                "host.yaml": "kind: Deployment\nspec:\n  template:\n    spec:\n      hostNetwork: true\n",
                "fine.yaml": "kind: Service\nspec:\n  type: ClusterIP\n",
            }
            for name, body in samples.items():
                with open(os.path.join(tmp, "base", name), "w") as f:
                    f.write(body)
            found = {what for _, what in public_exposure(tmp)}
            self.assertEqual(found, {"Ingress", "LoadBalancer", "inline type", "hostNetwork"})
            self.assertFalse(any(name.endswith("fine.yaml") for name, _ in public_exposure(tmp)))

    def test_there_is_no_service_at_all(self):
        for path in yaml_files(os.path.join(DEPLOY, "k3s")):
            with open(path) as f:
                self.assertIsNone(re.search(r"^kind:\s*Service\s*$", f.read(), re.M), path)

    def test_the_deployment_listens_on_loopback_with_exec_probes(self):
        text = code_of("k3s", "base", "deployment.yaml")
        self.assertIn('args: [console, --bind, "127.0.0.1:7482"]', text)
        self.assertNotIn("containerPort", text)
        self.assertNotIn("httpGet", text)
        self.assertNotIn("tcpSocket", text)
        self.assertIn("exec:", text)
        self.assertRegex(text, r"replicas:\s*1\b")
        self.assertIn("type: Recreate", text)

    def test_the_pod_is_hardened(self):
        text = read("k3s", "base", "deployment.yaml")
        for needle in ("runAsNonRoot: true", "readOnlyRootFilesystem: true", "allowPrivilegeEscalation: false", "drop: [ALL]",
                       "seccompProfile: {type: RuntimeDefault}", "automountServiceAccountToken: false", "enableServiceLinks: false"):
            self.assertIn(needle, text)
        self.assertNotIn("privileged: true", text)

    def test_the_store_is_on_a_pvc_and_the_profile_in_a_configmap(self):
        self.assertRegex(read("k3s", "base", "pvc.yaml"), r"kind:\s*PersistentVolumeClaim")
        self.assertIn("ReadWriteOnce", read("k3s", "base", "pvc.yaml"))
        self.assertRegex(read("k3s", "base", "configmap.yaml"), r"kind:\s*ConfigMap")
        self.assertIn("profile.toml", read("k3s", "base", "configmap.yaml"))
        deployment = read("k3s", "base", "deployment.yaml")
        self.assertIn("persistentVolumeClaim: {claimName: rita-state}", deployment)
        self.assertIn("configMap: {name: rita-profile}", deployment)

    def test_the_namespace_is_restricted_default_deny_with_no_ingress_rule(self):
        self.assertIn("pod-security.kubernetes.io/enforce: restricted", read("k3s", "base", "namespace.yaml"))
        self.assertIn('services.loadbalancers: "0"', read("k3s", "base", "namespace.yaml"))
        policy = read("k3s", "base", "networkpolicy.yaml")
        self.assertIn("policyTypes: [Ingress, Egress]", policy)
        self.assertIsNone(re.search(r"^\s*ingress:", policy, re.M))
        scratch = read("k3s", "components", "runner", "scratch.yaml")
        self.assertIsNone(re.search(r"^\s*(ingress|egress):", scratch, re.M))

    def test_every_kustomization_resource_exists(self):
        for path in yaml_files(os.path.join(DEPLOY, "k3s")):
            if os.path.basename(path) != "kustomization.yaml":
                continue
            with open(path) as f:
                text = f.read()
            for ref in re.findall(r"^\s+-\s+(?:path:\s*)?(\S+\.yaml|\.\./\S+)\s*$", text, re.M):
                self.assertTrue(os.path.exists(os.path.join(os.path.dirname(path), ref)), f"{path}: {ref}")


class NoWideBinds(unittest.TestCase):
    def test_nothing_in_deploy_binds_or_publishes_beyond_loopback(self):
        for directory, _, files in os.walk(DEPLOY):
            if os.path.basename(directory) in ("tests", "__pycache__"):
                continue
            for name in files:
                path = os.path.join(directory, name)
                with open(path, errors="replace") as f:
                    for number, line in enumerate(f, 1):
                        code = line.split("#", 1)[0]
                        for bind in re.findall(r"--bind[\"',\s=]+[\"']?([0-9a-fA-F.:\[\]]+)", code):
                            self.assertTrue(bind.startswith("127.0.0.1:"), f"{path}:{number}: binds {bind}")
                        if re.search(r"(?<![\d.])0\.0\.0\.0", code):
                            self.assertIn("cidr: 0.0.0.0/0", code, f"{path}:{number}: mentions 0.0.0.0")


class Single(unittest.TestCase):
    def test_compose_publishes_no_port_and_is_hardened(self):
        text = read("single", "compose.yaml")
        code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
        self.assertIsNone(re.search(r"^\s*ports:", code, re.M))
        self.assertIsNone(re.search(r"^\s*expose:", code, re.M))
        for needle in ("network_mode: host", "read_only: true", "cap_drop: [ALL]", "no-new-privileges:true", "pids_limit:", "mem_limit:",
                       'user: "65532:65532"', 'command: [console, --bind, "127.0.0.1:7482"]'):
            self.assertIn(needle, code)
        self.assertNotIn("privileged", code)

    def test_seeded_red_a_published_port_would_be_caught(self):
        bad = "services:\n  console:\n    ports:\n      - '7482:7482'\n"
        self.assertIsNotNone(re.search(r"^\s*ports:", bad, re.M))

    def test_the_units_are_hardened_and_the_console_is_on_loopback(self):
        console = read("single", "rita-console.service")
        self.assertIn("ExecStart=/usr/local/bin/rita console --bind 127.0.0.1:7482", console)
        for unit in (console, read("single", "rita.service")):
            for needle in ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes", "PrivateDevices=yes",
                           "CapabilityBoundingSet=\n", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX", "SystemCallFilter=@system-service",
                           "User=rita", "StateDirectory=rita"):
                self.assertIn(needle, unit)
            self.assertNotIn("User=root", unit)

    def test_the_image_runs_as_a_non_root_user_on_loopback(self):
        text = read("single", "Dockerfile")
        self.assertIn("USER 65532:65532", text)
        self.assertIn('CMD ["console", "--bind", "127.0.0.1:7482"]', text)
        self.assertNotIn("EXPOSE", text)


if __name__ == "__main__":
    unittest.main()
