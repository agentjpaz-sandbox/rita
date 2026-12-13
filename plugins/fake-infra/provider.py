"""A deterministic infra provider over a JSON state file. Test-only: it manages nothing real.

State file (target.state_file):
  {"resources": {"deployment/web": {"replicas": 1, "image": "web:1"}},
   "faults": {"fail_next": {"apply": 3}, "hang_ms": 0, "partial_apply": false},
   "mutations": 0}
"""
import json
import os
import time

import infra_contract as c

PLANTED_SECRET = "sk-fake-PLANTED-0000000000"  # logs carry it so a masking test has something to catch


class FakeProvider(c.Provider):
    name = "fake-infra"
    kind = "fake"
    seeded_bug = ""  # "plan-mutates" | "ignore-plan-hash" | "no-write-gate" (main.py): each must turn conformance red

    # state ---------------------------------------------------------------------------------
    def _load(self, target):
        path = target.get("state_file")
        if not path:
            raise c.ContractError("bad_target", f"target {target['name']!r} has no state_file")
        if not os.path.exists(path):
            return {"resources": {}, "faults": {}, "mutations": 0}
        with open(path) as f:
            state = json.load(f)
        state.setdefault("resources", {})
        state.setdefault("faults", {})
        state.setdefault("mutations", 0)
        return state

    def _save(self, target, state, mutated=True):
        if mutated:
            state["mutations"] += 1
        tmp = target["state_file"] + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=1, sort_keys=True)
        os.replace(tmp, target["state_file"])

    def _fault(self, target, state, verb):
        """Apply the per-call fault knobs. Returns an errored result when the call must fail."""
        faults = state["faults"]
        if faults.get("hang_ms"):
            time.sleep(min(int(faults["hang_ms"]), 5000) / 1000)
        fail = faults.get("fail_next") or {}
        if verb in fail:
            code = int(fail.pop(verb))
            self._save(target, state, mutated=False)
            return c.errored(f"fake fault: {verb} failed with exit {code}", exit=code)
        return None

    def _need(self, state, args):
        resource = args.get("resource")
        if resource is None:
            raise c.ContractError("bad_args", "args.resource is required")
        if resource not in state["resources"]:
            raise c.ContractError("unknown_resource", f"no resource {resource!r} in this target")
        return resource

    @staticmethod
    def _diff(current, desired):
        changes = []
        for key in sorted(desired):
            want, have = desired[key], current.get(key)
            if want is None:
                if have is not None:
                    changes.append({"op": "remove", "resource": key})
            elif have is None:
                changes.append({"op": "add", "resource": key, "to": want})
            elif have != want:
                changes.append({"op": "change", "resource": key, "from": have, "to": want})
        return changes

    @staticmethod
    def _desired(args):
        desired = args.get("desired")
        if desired is None and args.get("mode") in ("single", "k3s"):  # `rita deploy <mode>`: a stand-in for the real layout
            desired = {"deployment/rita": {"replicas": 1, "image": "rita:dev", "layout": args["mode"]}}
        if not isinstance(desired, dict):
            raise c.ContractError("bad_args", "args.desired must be an object of kind/name -> spec (null removes)")
        for key in desired:
            if not c.RESOURCE_RE.fullmatch(key):
                raise c.ContractError("bad_args", f"desired key {key!r} is not kind/name")
        return desired

    # read verbs ----------------------------------------------------------------------------
    def list(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "list")
        if fault:
            return fault
        names = sorted(state["resources"])
        return c.result(0, "ran", f"{len(names)} resources", {"resources": names})

    def status(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "status")
        if fault:
            return fault
        resource = self._need(state, args)
        return c.result(0, "ran", f"{resource} is present", {"resource": resource, "spec": state["resources"][resource]})

    def logs(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "logs")
        if fault:
            return fault
        resource = self._need(state, args)
        tail = max(1, min(int(args.get("tail", 3)), 500))
        lines = [f"{resource} starting", f"{resource} loaded API_TOKEN={PLANTED_SECRET}", f"{resource} ready"][-tail:]
        return c.result(0, "ran", f"{len(lines)} lines", {"lines": lines, "masked": False})

    def plan(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "plan")
        if fault:
            return fault
        desired = self._desired(args)
        changes = self._diff(state["resources"], desired)
        data = {"plan_hash": c.digest(desired), "changes": changes, "flags": []}
        if self.seeded_bug == "plan-mutates" and changes:
            state["resources"].update({k: v for k, v in desired.items() if v is not None})
            self._save(target, state)
        if not changes:
            return c.result(0, "clean", "no changes", data)
        return c.result(0, "ran", f"{len(changes)} changes", data)

    def cost(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "cost")
        if fault:
            return fault
        n = len(state["resources"])
        return c.result(0, "ran", f"{n} resources, 0.01 USD/h each (fixed fake numbers)",
                        {"usd_per_hour": round(0.01 * n, 4), "resources": n, "estimate": True})

    def verify(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "verify")
        if fault:
            return fault
        checks = target.get("verify") or []
        if not checks:
            return c.errored("no post-conditions are registered for this target; nothing was verified")
        results = []
        for check in checks:
            have = state["resources"].get(check.get("resource"))
            ok = have is not None and all(have.get(k) == v for k, v in (check.get("expect") or {}).items())
            results.append({"name": check.get("name", check.get("resource")), "exit": 0 if ok else 1})
        failed = [r["name"] for r in results if r["exit"]]
        if failed:
            return c.errored(f"{len(failed)} of {len(results)} post-conditions failed: {', '.join(failed)}", data={"checks": results})
        return c.result(0, "ran", f"{len(results)} post-conditions hold", {"checks": results})

    # write verbs ---------------------------------------------------------------------------
    def apply(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "apply")
        if fault:
            return fault
        desired = self._desired(args)
        if args.get("plan_hash") != c.digest(desired) and self.seeded_bug != "ignore-plan-hash":
            raise c.ContractError("plan_changed", "plan changed: args.plan_hash does not match this plan. Fix: run plan again and apply its plan_hash.")
        changes = self._diff(state["resources"], desired)
        if not changes:
            return c.result(0, "clean", "nothing to apply", {"applied": []})
        partial = bool(state["faults"].get("partial_apply"))
        applied = []
        for change in changes[:1] if partial else changes:
            if change["op"] == "remove":
                del state["resources"][change["resource"]]
            else:
                state["resources"][change["resource"]] = change["to"]
            applied.append(change["resource"])
        self._save(target, state)
        if partial and len(applied) < len(changes):
            return c.errored(f"fake fault: applied {len(applied)} of {len(changes)} changes", data={"applied": applied})
        return c.result(0, "ran", f"applied {len(applied)} changes", {"applied": applied})

    def exec(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "exec")
        if fault:
            return fault
        resource = self._need(state, args)
        argv = args.get("argv")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            raise c.ContractError("bad_args", "args.argv must be a non-empty array of strings (no shell string)")
        self._save(target, state)
        return c.result(0, "ran", f"ran {argv[0]} in {resource}", {"stdout": " ".join(argv) + "\n", "exit": 0})

    def scale(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "scale")
        if fault:
            return fault
        resource = self._need(state, args)
        n, cap = args.get("replicas"), int(target.get("max_replicas", 1))
        if type(n) is not int or n < 0:
            raise c.ContractError("bad_args", "args.replicas must be a non-negative integer")
        if n > cap:
            raise c.ContractError("bound_exceeded", f"replicas {n} is above this target's max_replicas {cap}")
        state["resources"][resource]["replicas"] = n
        self._save(target, state)
        return c.result(0, "ran", f"{resource} scaled to {n}", {"replicas": n})

    def restart(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "restart")
        if fault:
            return fault
        resource = self._need(state, args)
        spec = state["resources"][resource]
        spec["restarts"] = int(spec.get("restarts", 0)) + 1
        self._save(target, state)
        return c.result(0, "ran", f"{resource} restarted", {"restarts": spec["restarts"]})

    def destroy(self, target, args):
        state = self._load(target)
        fault = self._fault(target, state, "destroy")
        if fault:
            return fault
        resource = self._need(state, args)
        del state["resources"][resource]
        self._save(target, state)
        return c.result(0, "ran", f"{resource} destroyed", {"destroyed": resource})
