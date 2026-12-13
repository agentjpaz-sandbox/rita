"""Shared test harness: one sandbox per test with fake binaries first on PATH and a provider driven over stdio."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PLUGINS = os.path.join(REPO, "plugins")
FAKECLI = os.path.join(HERE, "fakes", "fakecli.py")
WRITE_VERBS = ("apply", "exec", "scale", "restart", "destroy")
READ_VERBS = ("list", "status", "logs", "plan", "cost", "verify")
VERBS = ("list", "status", "logs", "plan", "apply", "exec", "scale", "restart", "destroy", "cost", "verify")

KUSTOMIZE_RENDER = """apiVersion: v1
kind: ConfigMap
metadata:
  name: app-config
  namespace: app
data:
  k: v
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: app
spec:
  replicas: 1
"""
GET_JSON = json.dumps({"kind": "List", "items": [{"kind": "Deployment", "metadata": {"name": "web"}}],
                       "spec": {"replicas": 1}, "status": {"readyReplicas": 1}})
SECRET_TOKEN = "FlyV1 fm2_TEST_TOKEN_DO_NOT_LEAK"

KUBECTL_READS = ("get", "diff", "kustomize", "logs", "top", "version")
FLY_READS = ("list", "status", "logs", "validate", "show")
COMPOSE_READS = ("config", "ps", "logs", "version")
COMPOSE_RENDER = """name: rita-test
services:
  console:
    image: rita:dev
    network_mode: host
    read_only: true
  daemon:
    image: rita:dev
    network_mode: host
    read_only: true
"""
COMPOSE_PS = "".join(json.dumps({"Service": s, "State": "running", "Health": "healthy"}) + "\n" for s in ("console", "daemon"))


class Sandbox:
    """A temp directory with bin/kubectl, bin/fly and bin/docker fakes, a targets file, and one provider plugin."""

    def __init__(self, plugin, extra_env=None):
        self.plugin = plugin
        self.dir = tempfile.mkdtemp(prefix=f"rita-infra-{plugin}-")
        os.mkdir(os.path.join(self.dir, "bin"))
        for name in ("kubectl", "fly", "docker"):
            os.symlink(FAKECLI, os.path.join(self.dir, "bin", name))
        self.extra_env = extra_env or {}
        self.targets = {}
        self.grants = set()   # names of the grants the test core reports as active
        self.api_calls = []
        getattr(self, "_setup_" + plugin.replace("-", "_"))()
        self.write_targets()

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    # per-provider fixtures ------------------------------------------------------------------
    def _setup_fake_infra(self):
        self.state_file = self.path("state.json")
        with open(self.state_file, "w") as f:
            json.dump({"resources": {"deployment/web": {"replicas": 1, "image": "web:1"}}, "faults": {}, "mutations": 0}, f)
        base = {"kind": "fake", "state_file": self.state_file, "max_replicas": 1,
                "verify": [{"name": "web-present", "resource": "deployment/web", "expect": {}}]}
        self.targets = {"dev": dict(base, tags=["dev"]), "prod": dict(base, tags=["prod"]), "untagged": dict(base, tags=[])}
        desired = {"deployment/web": {"replicas": 1, "image": "web:2"}}
        self.plan_args = {"desired": desired}
        self.sample = {
            "list": {}, "status": {"resource": "deployment/web"}, "logs": {"resource": "deployment/web"},
            "plan": self.plan_args, "apply": self.plan_args, "cost": {}, "verify": {},
            "exec": {"resource": "deployment/web", "argv": ["true"]}, "scale": {"resource": "deployment/web", "replicas": 1},
            "restart": {"resource": "deployment/web"}, "destroy": {"resource": "deployment/web"},
        }

    def _setup_k3s(self):
        kubeconfig = self.path("kubeconfig")
        with open(kubeconfig, "w") as f:
            f.write("apiVersion: v1\nkind: Config\n# token: KUBE_TEST_SECRET_DO_NOT_LEAK\n")
        os.chmod(kubeconfig, 0o600)
        self.kustomize_dir = self.path("kustomize")
        os.mkdir(self.kustomize_dir)
        base = {"kind": "k3s", "context": "test-ctx", "kubeconfig_file": kubeconfig, "namespaces": ["app"],
                "scratch_namespace": "scratch", "max_replicas": 1, "rollout_timeout_s": 10,
                "verify": [{"name": "rollout", "kind": "rollout", "resource": "deployment/web"}]}
        self.targets = {"dev": dict(base, tags=["dev"]), "prod": dict(base, tags=["prod"]), "untagged": dict(base, tags=[])}
        self.rules([
            {"match": r"^kustomize ", "stdout": KUSTOMIZE_RENDER},
            {"match": r" diff ", "exit": 1, "stdout": "-  replicas: 2\n+  replicas: 1\n"},
            {"match": r" top pod", "stdout": "web-abc 1m 10Mi\n"},
            {"match": r" get .*-o json", "stdout": GET_JSON},
            {"match": r" logs ", "stdout": "line one\nline two\n"},
        ])
        self.plan_args = {"dir": self.kustomize_dir}
        self.sample = {
            "list": {}, "status": {"resource": "deployment/web"}, "logs": {"resource": "deployment/web"},
            "plan": self.plan_args, "apply": self.plan_args, "cost": {}, "verify": {},
            "exec": {"resource": "deployment/web", "argv": ["true"]}, "scale": {"resource": "deployment/web", "replicas": 1},
            "restart": {"resource": "deployment/web"}, "destroy": {"resource": "deployment/web"},
            "run": {"image": "busybox:1.36", "argv": ["true"], "timeout_seconds": 5},
        }

    def _setup_fly(self):
        token_file = self.path("fly-token")
        with open(token_file, "w") as f:
            f.write(SECRET_TOKEN + "\n")
        os.chmod(token_file, 0o600)
        self.fly_toml = self.path("fly.toml")
        with open(self.fly_toml, "w") as f:
            f.write('app = "example-batch"\nprimary_region = "ams"\n')
        base = {"kind": "fly", "app": "example-batch", "token_file": token_file, "max_count": 2,
                "allowed_sizes": ["shared-cpu-1x"], "verify": [{"name": "healthy", "kind": "checks_passing"}]}
        self.targets = {"dev": dict(base, tags=["dev"]), "prod": dict(base, tags=["prod"]), "untagged": dict(base, tags=[])}
        machines = [{"id": "148e000000aaaa", "state": "started", "region": "ams", "created_at": "2026-01-01T00:00:00Z",
                     "config": {"guest": {"cpu_kind": "shared", "cpus": 1}, "metadata": {}}, "checks": [{"status": "passing"}]}]
        self.rules([
            {"match": r"^machine list ", "stdout": json.dumps(machines)},
            {"match": r"^volumes list ", "stdout": "[]"},
            {"match": r"^status ", "stdout": "{}"},
            {"match": r"^config show ", "stdout": json.dumps({"app": "example-batch", "primary_region": "fra"})},
        ])
        self.plan_args = {"config": self.fly_toml}
        self.sample = {
            "list": {}, "status": {}, "logs": {}, "plan": self.plan_args, "apply": self.plan_args, "cost": {}, "verify": {},
            "exec": {"resource": "machine/148e000000aaaa", "argv": ["true"]}, "scale": {"count": 1},
            "restart": {"resource": "machine/148e000000aaaa"}, "destroy": {"resource": "machine/148e000000aaaa"},
            "reap": {},
        }

    def _setup_compose(self):
        self.compose_dir = self.path("single")
        os.mkdir(self.compose_dir)
        with open(os.path.join(self.compose_dir, "compose.yaml"), "w") as f:
            f.write(COMPOSE_RENDER)
        base = {"kind": "compose", "project": "rita-test", "dir": self.compose_dir, "wait_timeout_s": 10,
                "verify": [{"name": "healthy", "kind": "healthy"}]}
        self.targets = {"dev": dict(base, tags=["dev"]), "prod": dict(base, tags=["prod"]), "untagged": dict(base, tags=[])}
        self.compose_rules()
        self.plan_args = {"dir": self.compose_dir}
        self.sample = {
            "list": {}, "status": {"resource": "service/daemon"}, "logs": {"resource": "service/daemon"},
            "plan": self.plan_args, "apply": self.plan_args, "cost": {}, "verify": {},
            "exec": {"resource": "service/daemon", "argv": ["true"]}, "scale": {"resource": "service/daemon", "replicas": 1},
            "restart": {"resource": "service/daemon"}, "destroy": {"resource": "service/daemon"},
        }

    def compose_rules(self, render=COMPOSE_RENDER, ps=COMPOSE_PS, extra=()):
        self.rules(list(extra) + [
            {"match": r" config --services$", "stdout": "console\ndaemon\n"},
            {"match": r" config$", "stdout": render},
            {"match": r" ps --all --format json$", "stdout": ps},
            {"match": r" logs ", "stdout": "line one\nline two\n"},
        ])

    # driving ----------------------------------------------------------------------------------
    def write_targets(self):
        """Targets reach the provider through config.get; the file is for standalone runs (RITA_INFRA_TARGETS)."""
        with open(self.path("targets.json"), "w") as f:
            json.dump({"targets": self.targets}, f)

    def rules(self, rules):
        with open(self.path("rules.json"), "w") as f:
            json.dump(rules, f)
        if os.path.exists(self.path("used.json")):
            os.unlink(self.path("used.json"))

    def env(self):
        env = {"PATH": os.path.join(self.dir, "bin") + ":" + os.environ.get("PATH", ""), "HOME": self.dir}
        env.update(self.extra_env)
        return env

    def api(self, verb, args):
        """What the core would answer to an api callback. Returns (ok, value-or-error)."""
        self.api_calls.append((verb, args))
        if verb == "config.get":
            return True, self.targets if args.get("key") == "targets" else None
        if verb == "grants.check":
            if args.get("name") in self.grants:
                return True, {"active": True, "id": "g-" + str(abs(hash(args["name"])) % 10000)}
            return True, {"active": False, "request": "r-1"}
        return False, {"code": "capability_denied", "message": f"the test core does not serve {verb}"}

    def invoke(self, action, args):
        """One invoke over the real wire: a fresh plugin process, with this sandbox answering as the core."""
        request = {"v": 1, "id": "t1", "invoke": action, "args": args}
        proc = subprocess.Popen([sys.executable, os.path.join(PLUGINS, self.plugin, "main.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=self.env(), cwd=os.path.join(PLUGINS, self.plugin))
        try:
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    raise AssertionError(f"{self.plugin} closed its output with no reply: {proc.stderr.read()!r}")
                message = json.loads(line)
                if "api" not in message:
                    break
                ok, value = self.api(message["api"], message.get("args") or {})
                reply = {"api_reply": message["id"], "ok": ok, **({"value": value} if ok else {"error": value})}
                proc.stdin.write(json.dumps(reply) + "\n")
                proc.stdin.flush()
            proc.stdin.close()
            extra = proc.stdout.read()
            proc.wait(timeout=30)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
            if proc.poll() is None:
                proc.kill()
        assert not extra.strip(), f"{self.plugin} wrote more than one reply: {extra!r}"
        assert message.get("id") == "t1", message
        return message

    def calls(self):
        if not os.path.exists(self.path("calls.jsonl")):
            return []
        with open(self.path("calls.jsonl")) as f:
            return [json.loads(line) for line in f if line.strip()]

    def argvs(self):
        return [" ".join(c["argv"]) for c in self.calls()]

    def mutations(self):
        """How many times the backend was changed so far."""
        if self.plugin == "fake-infra":
            with open(self.state_file) as f:
                return json.load(f).get("mutations", 0)
        count = 0
        for call in self.calls():
            argv = call["argv"]
            if call["bin"] == "kubectl":
                words = [a for a in argv if not a.startswith("-") and a not in ("test-ctx", "app", "scratch")]
                verb = words[0] if words else ""
                dry = any(a.startswith("--dry-run=") for a in argv)
                read = verb in KUBECTL_READS or dry or (verb == "rollout" and "status" in argv)
            elif call["bin"] == "docker":
                rest = argv[5:] if "-f" in argv[:4] else argv[3:]
                read = argv[:2] != ["compose", "-p"] or (rest[:1] or [""])[0] in COMPOSE_READS
            else:
                read = any(word in argv[:3] for word in FLY_READS)
            count += 0 if read else 1
        return count

    def manifest(self):
        with open(os.path.join(PLUGINS, self.plugin, "plugin.toml"), "rb") as f:
            return tomllib.load(f)

    def plan_hash(self, target="prod"):
        reply = self.invoke("plan", dict(self.plan_args, target=target))
        return reply["result"]["data"]["plan_hash"]
