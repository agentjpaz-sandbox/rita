"""The k3s provider: builds `kubectl` command lines for the eleven contract verbs and reads the results.

Rules that hold for every call (tests/test_k3s.py checks them against a fake kubectl):
  * `--context <target.context>` and `--request-timeout` are on every cluster call; no ambient default.
  * The kubeconfig is named by the KUBECONFIG environment variable, never by an argument.
  * argv arrays only: no shell, no `-it`, no `--all`, no `-l`, no `--force`, no `--prune`.
  * A namespace must be on the target's allowlist.
"""
import contextlib
import json
import os
import re
import tempfile

import infra_contract as c
import runner

HINT = "install kubectl (https://dl.k8s.io/release/<version>/bin/linux/amd64/kubectl) or set the target's `kubectl` to its path."
WORKLOADS = ("deployment", "statefulset", "daemonset")
RESOURCE_KINDS = WORKLOADS + ("cronjob", "job", "pod", "configmap", "service", "networkpolicy", "persistentvolumeclaim")
PUBLIC_FLAGS = (
    ("Ingress", re.compile(r"^kind:\s*(Ingress|IngressRoute|Gateway|HTTPRoute)\s*$", re.M)),
    ("LoadBalancer", re.compile(r"^\s*type:\s*LoadBalancer\s*$", re.M)),
    ("NodePort", re.compile(r"^\s*type:\s*NodePort\s*$", re.M)),
    ("hostNetwork", re.compile(r"^\s*hostNetwork:\s*true\s*$", re.M)),
    ("hostPort", re.compile(r"^\s*-?\s*hostPort:\s*\d+\s*$", re.M)),
    ("privileged", re.compile(r"^\s*privileged:\s*true\s*$", re.M)),
)
CLUSTER_SCOPED = ("Namespace", "PriorityClass")


def manifest_index(rendered):
    """[{kind, name, namespace}] for each document of a `kubectl kustomize` render (block-style YAML)."""
    out = []
    for doc in re.split(r"^---\s*$", rendered, flags=re.M):
        kind = re.search(r"^kind:\s*(\S+)\s*$", doc, re.M)
        meta = re.search(r"^metadata:\s*\n((?:[ \t]+.*\n?|\s*\n)*)", doc, re.M)
        if not kind or not meta:
            if doc.strip():
                out.append({"kind": kind.group(1) if kind else "?", "name": "?", "namespace": None})
            continue
        name = re.search(r"^  name:\s*[\"']?([^\s\"']+)", meta.group(1), re.M)
        ns = re.search(r"^  namespace:\s*[\"']?([^\s\"']+)", meta.group(1), re.M)
        out.append({"kind": kind.group(1), "name": name.group(1) if name else "?", "namespace": ns.group(1) if ns else None})
    return out


def public_flags(rendered):
    return [name for name, pattern in PUBLIC_FLAGS if pattern.search(rendered)]


class K3sProvider(c.Provider):
    name = "k3s"
    kind = "k3s"
    extra_writes = ("run",)  # the scratch-pod runner creates a pod: same write gate

    # plumbing ------------------------------------------------------------------------------
    @contextlib.contextmanager
    def _kube(self, target):
        """Yield the child environment. The kubeconfig reaches kubectl by KUBECONFIG only."""
        context = target.get("context")
        if not isinstance(context, str) or not context:
            raise c.ContractError("bad_target", f"target {target['name']!r} needs an explicit `context`; the ambient default is never used.")
        path, temp = target.get("kubeconfig_file"), None
        if not path:
            handle = target.get("credential")
            if not handle or self.api is None:
                raise c.ContractError("bad_target", f"target {target['name']!r} needs `kubeconfig_file`, or `credential = 'kubeconfig'` (the secret this plugin declares).")
            info = self.api("secrets.handle", {"name": handle})
            value = self.api("secrets.reveal", {"handle": info["handle"] if isinstance(info, dict) else info})
            fd, temp = tempfile.mkstemp(prefix="rita-kubeconfig-")
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(value)
            path = temp
        try:
            yield {"KUBECONFIG": path}
        finally:
            if temp:
                os.unlink(temp)

    def _base(self, target, namespace=None, request_timeout=10):
        argv = [target.get("kubectl", "kubectl"), "--context", target["context"], f"--request-timeout={int(request_timeout)}s"]
        if namespace:
            argv += ["-n", namespace]
        return argv

    def _ns(self, target, args):
        allowed = target.get("namespaces") or []
        ns = args.get("namespace", allowed[0] if allowed else None)
        if not isinstance(ns, str) or not c.NAME_RE.fullmatch(ns) or ns not in allowed:
            raise c.ContractError("forbidden", f"namespace {ns!r} is not on target {target['name']!r}'s allowlist {allowed}.")
        return ns

    @staticmethod
    def _resource(args, kinds):
        resource = args.get("resource")
        if resource is None:
            raise c.ContractError("bad_args", "args.resource is required (kind/name)")
        kind, name = resource.split("/", 1)
        if kind not in kinds or name in ("all", "*"):
            raise c.ContractError("forbidden", f"{resource!r}: this verb takes one of {', '.join(kinds)} by exact name.")
        return resource, kind, name

    def _kubectl(self, env, argv, stdin=None, timeout=30):
        return c.run_cmd(argv, env=env, stdin=stdin, timeout=timeout, hint=HINT)

    def _render(self, target, args):
        if args.get("mode") == "single":
            raise c.ContractError("unsupported", "the k3s provider cannot deploy the `single` layout; it applies kustomize directories. "
                                  "Fix: use deploy/single/install.sh on the machine, or `rita deploy k3s`.")
        directory = args.get("dir")
        if not isinstance(directory, str) or not os.path.isabs(directory) or not os.path.isdir(directory):
            raise c.ContractError("bad_args", "args.dir must be the absolute path of a kustomize directory")
        code, out, err = c.run_cmd([target.get("kubectl", "kubectl"), "kustomize", directory], timeout=60, hint=HINT)
        if code != 0 or not out.strip():
            return None, c.errored(f"kubectl kustomize failed ({code}): {c.clip(err, 2000).strip()}", exit=code or 1)
        return out, None

    def _check_render(self, target, rendered):
        """Refuse a render that leaves the target's namespaces. Returns (objects, flags)."""
        objects, allowed = manifest_index(rendered), target.get("namespaces") or []
        for o in objects:
            ns = o["name"] if o["kind"] == "Namespace" else o["namespace"]
            if o["kind"] in CLUSTER_SCOPED and o["kind"] != "Namespace":
                continue
            if ns not in allowed:
                raise c.ContractError("forbidden", f"{o['kind']}/{o['name']} is in namespace {ns!r}, which is not on target {target['name']!r}'s allowlist {allowed}.")
        return objects, public_flags(rendered)

    # read verbs ----------------------------------------------------------------------------
    def list(self, target, args):
        ns = self._ns(target, args)
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, ns) + ["get", "deploy,sts,ds,cronjob,job,pod", "-o", "json"])
        if code != 0:
            return c.errored(f"kubectl get failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        try:
            items = json.loads(out).get("items", [])
        except ValueError:
            return c.errored("kubectl get returned output that is not JSON")
        names = sorted(f"{i.get('kind', '?').lower()}/{i.get('metadata', {}).get('name', '?')}" for i in items)
        return c.result(0, "ran", f"{len(names)} resources in {ns}", {"namespace": ns, "resources": names})

    def status(self, target, args):
        ns = self._ns(target, args)
        resource, kind, name = self._resource(args, RESOURCE_KINDS)
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, ns) + ["get", resource, "-o", "json"])
            if code != 0:
                return c.errored(f"kubectl get {resource} failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
            try:
                obj = json.loads(out)
            except ValueError:
                return c.errored("kubectl get returned output that is not JSON")
            rollout = None
            if kind in WORKLOADS:
                rc, ro, re_ = self._kubectl(env, self._base(target, ns) + ["rollout", "status", resource, "--timeout=5s"], timeout=20)
                rollout = {"exit": rc, "message": c.clip(ro or re_, 500).strip()}
            ec, eo, _ = self._kubectl(env, self._base(target, ns) + ["get", "events", "--field-selector", f"involvedObject.name={name}", "-o", "json"])
        events = []
        if ec == 0:
            try:
                events = [{"type": e.get("type"), "reason": e.get("reason"), "message": c.clip(e.get("message", ""), 300)}
                          for e in json.loads(eo).get("items", [])][-5:]
            except ValueError:
                events = []
        spec, st = obj.get("spec", {}), obj.get("status", {})
        data = {
            "resource": resource, "namespace": ns, "replicas": spec.get("replicas"), "ready": st.get("readyReplicas", 0),
            "phase": st.get("phase"), "conditions": [{"type": k.get("type"), "status": k.get("status")} for k in st.get("conditions", [])],
            "restarts": sum(s.get("restartCount", 0) for s in st.get("containerStatuses", [])),
            "rollout": rollout, "events": events,
        }
        if rollout and rollout["exit"] != 0:
            return c.errored(f"{resource} is not rolled out: {rollout['message']}", exit=rollout["exit"], data=data)
        return c.result(0, "ran", f"{resource}: {data['ready']}/{data['replicas']} ready" if kind in WORKLOADS else f"{resource}: {data['phase'] or 'present'}", data)

    def logs(self, target, args):
        ns = self._ns(target, args)
        resource, _, _ = self._resource(args, WORKLOADS + ("job", "pod"))
        tail = args.get("tail", 100)
        since = args.get("since", "1h")
        if type(tail) is not int or not 1 <= tail <= 500:
            raise c.ContractError("bad_args", "args.tail must be an integer from 1 to 500")
        if not isinstance(since, str) or not re.fullmatch(r"\d{1,4}[smh]", since):
            raise c.ContractError("bad_args", "args.since must look like 30s, 15m or 2h")
        argv = self._base(target, ns) + ["logs", resource]
        container = args.get("container")
        if container is not None:
            if not isinstance(container, str) or not c.NAME_RE.fullmatch(container):
                raise c.ContractError("bad_args", "args.container is not a container name")
            argv += ["-c", container]
        argv += [f"--tail={tail}", f"--since={since}", f"--limit-bytes={c.MAX_OUTPUT}"]
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, argv)
        if code != 0:
            return c.errored(f"kubectl logs failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        lines = c.clip(out).splitlines()
        return c.result(0, "ran", f"{len(lines)} lines from {resource}", {"lines": lines, "masked": False})

    def plan(self, target, args):
        rendered, failure = self._render(target, args)
        if failure:
            return failure
        objects, flags = self._check_render(target, rendered)
        data = {"plan_hash": c.digest(rendered), "flags": flags, "first_apply": False,
                "objects": [f"{o['kind']}/{o['name']}" for o in objects]}
        server = ["--server-side", "--field-manager=rita"]
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target) + ["diff"] + server + ["-f", "-"], stdin=rendered, timeout=60)
            dry = "server"
            if code > 1:
                missing = re.search(r'namespaces "([^"]+)" not found', err)
                new_ns = {o["name"] for o in objects if o["kind"] == "Namespace"}
                if not (missing and missing.group(1) in new_ns):
                    return c.errored(f"kubectl diff failed ({code}): {c.clip(err, 2000).strip()}", exit=code, data=data)
                # The namespace is created by this very plan: the server cannot diff or dry-run objects inside it yet.
                data["first_apply"], dry = True, "client"
                out = f"namespace {missing.group(1)} does not exist yet, so the server cannot diff this plan; everything in that namespace is new.\n"
                code = 1
            apply = ["apply", f"--dry-run={dry}"] + (server if dry == "server" else []) + ["-f", "-"]
            dcode, dout, derr = self._kubectl(env, self._base(target) + apply, stdin=rendered, timeout=60)
        data.update(diff=c.clip(out, 20000), dry_run=dry, dry_run_output=c.clip(dout, 4000))
        if dcode != 0:
            return c.errored(f"kubectl apply --dry-run={dry} refused the plan ({dcode}): {c.clip(derr, 2000).strip()}", exit=dcode, data=data)
        note = f" Flags: {', '.join(flags)}." if flags else ""
        if code == 0:
            return c.result(0, "clean", f"no changes ({len(objects)} objects).{note}", data)
        return c.result(0, "ran", f"changes pending in {len(objects)} objects; apply with plan_hash {data['plan_hash'][:12]}.{note}", data)

    def cost(self, target, args):
        ns = self._ns(target, args)
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, ns) + ["top", "pod", "--no-headers"])
            qcode, qout, qerr = self._kubectl(env, self._base(target, ns) + ["get", "resourcequota,pvc", "-o", "json"])
        if code != 0:
            return c.errored(f"kubectl top failed ({code}); without metrics-server there is no usage to report, and none is not zero: {c.clip(err, 500).strip()}", exit=code)
        if qcode != 0:
            return c.errored(f"kubectl get resourcequota,pvc failed ({qcode}): {c.clip(qerr, 500).strip()}", exit=qcode)
        pods = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                pods.append({"pod": parts[0], "cpu": parts[1], "memory": parts[2]})
        try:
            items = json.loads(qout).get("items", [])
        except ValueError:
            return c.errored("kubectl get returned output that is not JSON")
        quota = [{"name": i["metadata"]["name"], "used": i.get("status", {}).get("used", {})} for i in items if i.get("kind") == "ResourceQuota"]
        pvcs = [{"name": i["metadata"]["name"], "storage": i.get("spec", {}).get("resources", {}).get("requests", {}).get("storage")}
                for i in items if i.get("kind") == "PersistentVolumeClaim"]
        return c.result(0, "ran", f"{len(pods)} pods, {len(pvcs)} volumes in {ns}; usd is unknown (resource use only)",
                        {"namespace": ns, "pods": pods, "quota": quota, "pvcs": pvcs, "usd": None})

    def verify(self, target, args):
        checks = target.get("verify") or []
        if not checks:
            return c.errored("no post-conditions are registered for this target; \"the pod is Running\" is not one. Fix: add `verify` checks to the target.")
        results = []
        with self._kube(target) as env:
            for check in checks:
                ns = self._ns(target, {"namespace": check["namespace"]} if "namespace" in check else {})
                kind, label = check.get("kind"), check.get("name", check.get("kind"))
                if kind == "rollout":
                    resource, _, _ = self._resource(check, WORKLOADS)
                    code, out, err = self._kubectl(env, self._base(target, ns, 45) + ["rollout", "status", resource, "--timeout=30s"], timeout=60)
                elif kind == "exec":
                    resource, _, _ = self._resource(check, WORKLOADS + ("pod",))
                    argv = self._base(target, ns, 30) + ["exec", resource]
                    if check.get("container"):
                        argv += ["-c", check["container"]]
                    code, out, err = self._kubectl(env, argv + ["--"] + [str(a) for a in check["argv"]], timeout=45)
                elif kind == "no_public_exposure":
                    code, out, err = self._kubectl(env, self._base(target, ns) + ["get", "service,ingress", "-o", "json"])
                    if code == 0:
                        try:
                            bad = [f"{i['kind']}/{i['metadata']['name']}" for i in json.loads(out).get("items", [])
                                   if i.get("kind") == "Ingress" or i.get("spec", {}).get("type") in ("LoadBalancer", "NodePort")]
                        except (ValueError, KeyError):
                            bad = ["unreadable output"]
                        code, out = (1, "public: " + ", ".join(bad)) if bad else (0, "no Ingress, LoadBalancer or NodePort")
                else:
                    code, out, err = 2, "", f"unknown check kind {kind!r}"
                results.append({"name": label, "kind": kind, "exit": code, "output": c.clip((out or err), 500).strip()})
        failed = [r["name"] for r in results if r["exit"] != 0]
        if failed:
            return c.errored(f"{len(failed)} of {len(results)} post-conditions failed: {', '.join(failed)}", data={"checks": results})
        return c.result(0, "ran", f"{len(results)} post-conditions hold", {"checks": results})

    # write verbs ---------------------------------------------------------------------------
    def apply(self, target, args):
        plan_hash = args.get("plan_hash")
        if not isinstance(plan_hash, str) or not plan_hash:
            raise c.ContractError("bad_args", "apply needs args.plan_hash from a plan of the same directory")
        rendered, failure = self._render(target, args)
        if failure:
            return failure
        if c.digest(rendered) != plan_hash:
            raise c.ContractError("plan_changed", "plan changed: the directory no longer renders to the plan that was approved. Fix: run plan again and review it.")
        objects, flags = self._check_render(target, rendered)
        unexpected = [f for f in flags if f not in (target.get("allow_flags") or [])]
        if unexpected:
            raise c.ContractError("forbidden", f"the plan contains {', '.join(unexpected)}, which this target does not allow. Fix: remove it; rita workloads are reached over the tailnet, not a public address.")
        timeout = max(10, min(int(target.get("rollout_timeout_s", 120)), 900))
        data = {"plan_hash": plan_hash, "objects": [f"{o['kind']}/{o['name']}" for o in objects], "rollouts": []}
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, None, 30) + ["apply", "--server-side", "--field-manager=rita", "-f", "-"], stdin=rendered, timeout=120)
            data["output"] = c.clip(out, 8000)
            if code != 0:
                return c.errored(f"kubectl apply failed ({code}): {c.clip(err, 2000).strip()}", exit=code, data=data)
            for o in objects:
                if o["kind"].lower() in WORKLOADS:
                    resource = f"{o['kind'].lower()}/{o['name']}"
                    rc, ro, re_ = self._kubectl(env, self._base(target, o["namespace"], timeout + 10) + ["rollout", "status", resource, f"--timeout={timeout}s"], timeout=timeout + 20)
                    data["rollouts"].append({"resource": resource, "exit": rc, "message": c.clip(ro or re_, 500).strip()})
        failed = [r["resource"] for r in data["rollouts"] if r["exit"] != 0]
        if failed:
            return c.errored(f"applied, but the rollout did not finish: {', '.join(failed)}", data=data)
        return c.result(0, "ran", f"applied {len(objects)} objects; {len(data['rollouts'])} rollouts finished", data)

    def exec(self, target, args):
        ns = self._ns(target, args)
        resource, _, _ = self._resource(args, WORKLOADS + ("pod",))
        argv = args.get("argv")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            raise c.ContractError("bad_args", "args.argv must be a non-empty array of strings (no shell string)")
        timeout = args.get("timeout_seconds", 30)
        if type(timeout) is not int or not 1 <= timeout <= 300:
            raise c.ContractError("bad_args", "args.timeout_seconds must be an integer from 1 to 300")
        cmd = self._base(target, ns, timeout) + ["exec", resource]
        if args.get("container"):
            if not c.NAME_RE.fullmatch(str(args["container"])):
                raise c.ContractError("bad_args", "args.container is not a container name")
            cmd += ["-c", args["container"]]
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, cmd + ["--"] + argv, timeout=timeout + 10)
        data = {"exit": code, "stdout": c.clip(out), "stderr": c.clip(err, 4000)}
        if code != 0:
            return c.errored(f"command exited {code} in {resource}", exit=code, data=data)
        return c.result(0, "ran", f"command exited 0 in {resource}", data)

    def scale(self, target, args):
        ns = self._ns(target, args)
        resource, _, _ = self._resource(args, ("deployment", "statefulset"))
        n, cap = args.get("replicas"), int(target.get("max_replicas", 1))
        if type(n) is not int or n < 0:
            raise c.ContractError("bad_args", "args.replicas must be a non-negative integer")
        if n > cap:
            raise c.ContractError("bound_exceeded", f"replicas {n} is above target {target['name']!r}'s max_replicas {cap}.")
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, ns) + ["scale", resource, f"--replicas={n}"])
        if code != 0:
            return c.errored(f"kubectl scale failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"{resource} scaled to {n}", {"replicas": n, "output": out.strip()})

    def restart(self, target, args):
        ns = self._ns(target, args)
        resource, _, _ = self._resource(args, WORKLOADS)
        timeout = max(10, min(int(target.get("rollout_timeout_s", 120)), 900))
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, ns) + ["rollout", "restart", resource])
            if code != 0:
                return c.errored(f"kubectl rollout restart failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
            rc, ro, re_ = self._kubectl(env, self._base(target, ns, timeout + 10) + ["rollout", "status", resource, f"--timeout={timeout}s"], timeout=timeout + 20)
        if rc != 0:
            return c.errored(f"{resource} was restarted but the rollout did not finish: {c.clip(ro or re_, 500).strip()}", exit=rc)
        return c.result(0, "ran", f"{resource} restarted and rolled out", {"output": ro.strip()})

    def destroy(self, target, args):
        ns = self._ns(target, args)
        resource, _, _ = self._resource(args, RESOURCE_KINDS)
        with self._kube(target) as env:
            code, out, err = self._kubectl(env, self._base(target, ns) + ["delete", resource, "--wait=false"])
        if code != 0:
            return c.errored(f"kubectl delete failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"{resource} deleted", {"destroyed": resource, "output": out.strip()})

    # runner --------------------------------------------------------------------------------
    def run(self, target, args):
        ns = target.get("scratch_namespace")
        if not isinstance(ns, str) or not c.NAME_RE.fullmatch(ns):
            raise c.ContractError("bad_target", f"target {target['name']!r} has no `scratch_namespace`; the runner never picks one itself.")
        with self._kube(target) as env:
            try:
                pod = runner.ScratchPod(self._base(target, ns), env, ns, args)
            except ValueError as e:
                raise c.ContractError("bad_args", str(e)) from None
            code, log = pod.run()
        data = {"exit": code, "log_tail": c.clip(log, 16384), "pod": pod.name, "namespace": ns, "cleaned": pod.cleaned}
        if code != 0:
            return c.errored(f"scratch pod {pod.name} finished with exit {code}", exit=code, data=data)
        return c.result(0, "ran", f"scratch pod {pod.name} exited 0 and was removed", data)
