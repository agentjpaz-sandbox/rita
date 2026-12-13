"""The fly provider: builds `fly` (flyctl) command lines for the contract verbs, plus the idle-Machine reaper.

Every flag spelling here is from memory and marked UNVERIFIED in README.md: no flyctl binary and no
network path to Fly existed where this was written. The tests pin the argv this module builds against
a fake `fly`; they do not prove flyctl accepts it.

Rules that hold for every call:
  * `-a <target.app>` is on every call; one target is one app.
  * The token travels in the FLY_API_TOKEN environment variable, never in argv.
  * `fly apps destroy` is never issued.
"""
import contextlib
import datetime
import json
import os
import re
import shlex
import time
import tomllib

import infra_contract as c

HINT = "install flyctl (https://fly.io/docs/flyctl/install/) or set the target's `fly` to its path."
ID_RE = re.compile(r"[A-Za-z0-9_]{6,40}")
TTL_KEY = "rita_ttl"
HERE = os.path.dirname(os.path.abspath(__file__))


def load_prices(path=None):
    with open(path or os.path.join(HERE, "prices.json")) as f:
        return json.load(f)


def parse_time(text):
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def reason_to_reap(machine, now, grace, stopped_after):
    """Why a Machine should be reaped, or None. Only Machines carrying this plugin's TTL metadata qualify.

    Past its own TTL plus the grace period, or stopped for longer than `stopped_after` seconds since creation.
    """
    if machine.get("state") in ("destroyed", "destroying"):
        return None
    raw = ((machine.get("config") or {}).get("metadata") or {}).get(TTL_KEY)
    try:
        ttl = float(raw)
    except (TypeError, ValueError):
        return None
    age = now - parse_time(machine.get("created_at"))
    if age > ttl + grace:
        return f"past_ttl({int(ttl)}s)"
    if machine.get("state") == "stopped" and age > stopped_after:
        return "stopped"
    return None


class FlyProvider(c.Provider):
    name = "fly"
    kind = "fly"
    extra_reads = ("reap_plan",)
    extra_writes = ("reap",)
    now = staticmethod(time.time)

    # plumbing ------------------------------------------------------------------------------
    @contextlib.contextmanager
    def _fly(self, target):
        app = target.get("app")
        if not isinstance(app, str) or not c.NAME_RE.fullmatch(app):
            raise c.ContractError("bad_target", f"target {target['name']!r} needs an explicit `app`.")
        if target.get("token_file"):
            with open(target["token_file"]) as f:
                token = f.read().strip()
        else:
            handle = target.get("credential")
            if not handle or self.api is None:
                raise c.ContractError("bad_target", f"target {target['name']!r} needs `token_file`, or `credential = 'fly-token'` (the secret this plugin declares).")
            info = self.api("secrets.handle", {"name": handle})
            token = str(self.api("secrets.reveal", {"handle": info["handle"] if isinstance(info, dict) else info})).strip()
        yield {"FLY_API_TOKEN": token, "FLY_NO_UPDATE_CHECK": "1"}

    def _call(self, target, env, args, timeout=30, stdin=None):
        return c.run_cmd([target.get("fly", "fly"), *args, "-a", target["app"]], env=env, stdin=stdin, timeout=timeout, hint=HINT)

    @staticmethod
    def _machine(args, kinds=("machine",)):
        resource = args.get("resource")
        if resource is None:
            raise c.ContractError("bad_args", f"args.resource is required ({' or '.join(k + '/<id>' for k in kinds)})")
        kind, ident = resource.split("/", 1)
        if kind not in kinds or not ID_RE.fullmatch(ident):
            raise c.ContractError("forbidden", f"{resource!r}: this verb takes {' or '.join(k + '/<id>' for k in kinds)}. The app itself is never restarted or destroyed here.")
        return kind, ident

    def _machines(self, target, env):
        code, out, err = self._call(target, env, ["machine", "list", "--json"])
        if code != 0:
            return None, c.errored(f"fly machine list failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        try:
            machines = json.loads(out or "[]")
            if not isinstance(machines, list):
                raise ValueError
        except ValueError:
            return None, c.errored("fly machine list returned output that is not a JSON array")
        return machines, None

    @staticmethod
    def _size(machine):
        guest = (machine.get("config") or {}).get("guest") or {}
        return (machine.get("config") or {}).get("size") or guest.get("size") or (
            f"{guest.get('cpu_kind')}-cpu-{guest.get('cpus')}x" if guest.get("cpu_kind") == "shared" and guest.get("cpus")
            else f"performance-{guest.get('cpus')}x" if guest.get("cpu_kind") == "performance" and guest.get("cpus") else None)

    def _batch_argv(self, target, batch):
        if not isinstance(batch, dict):
            raise c.ContractError("bad_args", "args.batch must be an object")
        image, size, region, ttl, name = (batch.get(k) for k in ("image", "vm_size", "region", "ttl_seconds", "name"))
        if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}", image):
            raise c.ContractError("bad_args", "batch.image must be an image reference")
        if type(ttl) is not int or not 60 <= ttl <= 86400:
            raise c.ContractError("forbidden", "a batch Machine needs batch.ttl_seconds (60 to 86400): without a TTL the reaper cannot tell it is abandoned.")
        if batch.get("rm", True) is not True:
            raise c.ContractError("forbidden", "a batch Machine must be auto-destroyed (--rm); batch.rm cannot be turned off.")
        if size not in (target.get("allowed_sizes") or []):
            raise c.ContractError("bound_exceeded", f"vm_size {size!r} is not in target {target['name']!r}'s allowed_sizes {target.get('allowed_sizes') or []}.")
        if not isinstance(region, str) or not re.fullmatch(r"[a-z]{3}", region):
            raise c.ContractError("bad_args", "batch.region must be a three-letter region code")
        if not isinstance(name, str) or not c.NAME_RE.fullmatch(name):
            raise c.ContractError("bad_args", "batch.name must be a lowercase name")
        argv = ["machine", "run", image, "--rm", "--restart", "no", "--vm-size", size, "--region", region,
                "--metadata", f"{TTL_KEY}={ttl}", "--name", name]
        if batch.get("env"):
            raise c.ContractError("forbidden", "batch.env is not supported in v1: pass inputs as presigned URLs in batch.argv, never secrets.")
        command = batch.get("argv") or []
        if not all(isinstance(a, str) for a in command):
            raise c.ContractError("bad_args", "batch.argv must be an array of strings")
        return argv, command, size

    # read verbs ----------------------------------------------------------------------------
    def list(self, target, args):
        with self._fly(target) as env:
            machines, failure = self._machines(target, env)
            if failure:
                return failure
            code, out, err = self._call(target, env, ["volumes", "list", "--json"])
        if code != 0:
            return c.errored(f"fly volumes list failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        try:
            volumes = json.loads(out or "[]")
        except ValueError:
            return c.errored("fly volumes list returned output that is not JSON")
        resources = sorted([f"machine/{m.get('id')}" for m in machines] + [f"volume/{v.get('id')}" for v in volumes])
        return c.result(0, "ran", f"{len(machines)} machines, {len(volumes)} volumes in {target['app']}",
                        {"app": target["app"], "resources": resources,
                         "machines": [{"id": m.get("id"), "state": m.get("state"), "region": m.get("region"), "size": self._size(m)} for m in machines]})

    def status(self, target, args):
        with self._fly(target) as env:
            if args.get("resource"):
                _, ident = self._machine(args)
                code, out, err = self._call(target, env, ["machine", "status", ident])
                data = {"resource": args["resource"], "output": c.clip(out, 8000)}
            else:
                code, out, err = self._call(target, env, ["status", "--json"])
                try:
                    data = {"app": target["app"], "status": json.loads(out)} if code == 0 else {}
                except ValueError:
                    return c.errored("fly status returned output that is not JSON")
        if code != 0:
            return c.errored(f"fly status failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"status of {args.get('resource') or target['app']}", data)

    def logs(self, target, args):
        tail = args.get("tail", 100)
        if type(tail) is not int or not 1 <= tail <= 500:
            raise c.ContractError("bad_args", "args.tail must be an integer from 1 to 500")
        argv = ["logs", "--no-tail"]
        if args.get("resource"):
            argv += ["--machine", self._machine(args)[1]]
        with self._fly(target) as env:
            code, out, err = self._call(target, env, argv, timeout=60)
        if code != 0:
            return c.errored(f"fly logs failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        lines = c.clip(out).splitlines()[-tail:]
        return c.result(0, "ran", f"{len(lines)} lines", {"lines": lines, "masked": False})

    def plan(self, target, args):
        if "batch" in args:
            argv, command, size = self._batch_argv(target, args["batch"])
            prices = load_prices(target.get("prices_file"))
            rate = prices["usd_per_hour"].get(size)
            full = [target.get("fly", "fly"), *argv, "-a", target["app"]] + (["--"] + command if command else [])
            data = {"mode": "batch", "argv": full, "plan_hash": c.digest(full), "vm_size": size, "flags": [],
                    "usd_per_hour_estimate": rate, "prices_as_of": prices["as_of"], "estimate": True,
                    "note": "Nothing was created. Fly has no server-side dry run; this is the exact command apply will run."}
            if rate is None:
                return c.errored(f"no price is known for vm_size {size!r} (table dated {prices['as_of']}); refusing to call that zero.", data=data)
            return c.result(0, "ran", f"would run one {size} Machine, about {rate} USD/h (estimate, table dated {prices['as_of']})", data)
        config = args.get("config")
        if config is None and args.get("mode"):
            raise c.ContractError("unsupported", "rita does not deploy itself to Fly: there is no long-running Fly layout under deploy/. "
                                  "Fix: use `rita deploy k3s` or deploy/single.")
        if not isinstance(config, str) or not os.path.isabs(config) or not os.path.isfile(config):
            raise c.ContractError("bad_args", "plan needs args.config (absolute path of a fly.toml) or args.batch")
        with open(config, "rb") as f:
            raw = f.read()
        try:
            local = tomllib.loads(raw.decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            return c.errored(f"{config} is not valid TOML: {e}")
        if local.get("app") not in (None, target["app"]):
            raise c.ContractError("forbidden", f"{config} names app {local.get('app')!r}; this target is {target['app']!r}.")
        with self._fly(target) as env:
            code, out, err = self._call(target, env, ["config", "validate", "-c", config])
            if code != 0:
                return c.errored(f"fly config validate failed ({code}): {c.clip(err or out, 2000).strip()}", exit=code)
            scode, sout, serr = self._call(target, env, ["config", "show"])
        data = {"mode": "deploy", "plan_hash": c.digest(raw), "flags": [],
                "note": "Fly has no server-side dry run for deploy; the diff below compares top-level config keys only."}
        if scode != 0:
            data["changes"] = ["(the app has no deployed config to compare with)"]
            return c.result(0, "ran", "config is valid; no deployed config to compare with", data)
        try:
            remote = json.loads(sout)
        except ValueError:
            return c.errored("fly config show returned output that is not JSON", data=data)
        data["changes"] = sorted(k for k in set(local) | set(remote) if local.get(k) != remote.get(k))
        if not data["changes"]:
            return c.result(0, "clean", "config matches what is deployed (a deploy may still roll a new image)", data)
        return c.result(0, "ran", f"config differs in: {', '.join(data['changes'])}", data)

    def cost(self, target, args):
        prices = load_prices(target.get("prices_file"))
        with self._fly(target) as env:
            machines, failure = self._machines(target, env)
        if failure:
            return failure
        rows, unknown, total = [], [], 0.0
        for m in machines:
            if m.get("state") in ("destroyed", "destroying"):
                continue
            size = self._size(m)
            rate = prices["usd_per_hour"].get(size)
            if rate is None:
                unknown.append(f"{m.get('id')} ({size})")
                continue
            running = m.get("state") == "started"
            hours = max(0.0, (self.now() - parse_time(m.get("created_at"))) / 3600)
            rows.append({"id": m.get("id"), "size": size, "state": m.get("state"), "usd_per_hour": rate if running else 0.0, "hours_since_created": round(hours, 2)})
            total += rate if running else 0.0
        data = {"machines": rows, "usd_per_hour": round(total, 4), "estimate": True, "prices_as_of": prices["as_of"]}
        if unknown:
            return c.errored(f"no price is known for: {', '.join(unknown)} (table dated {prices['as_of']}); an unknown size is not $0.", data=data)
        return c.result(0, "ran", f"about {data['usd_per_hour']} USD/h for {len(rows)} machines (estimate, table dated {prices['as_of']}; stopped machines counted as 0)", data)

    def verify(self, target, args):
        checks = target.get("verify") or []
        if not checks:
            return c.errored("no post-conditions are registered for this target; nothing was verified. Fix: add `verify` checks to the target.")
        results = []
        with self._fly(target) as env:
            for check in checks:
                if check.get("kind") != "checks_passing":
                    results.append({"name": check.get("name", "?"), "exit": 2, "output": f"unknown check kind {check.get('kind')!r}"})
                    continue
                machines, failure = self._machines(target, env)
                if failure:
                    results.append({"name": check.get("name", "checks_passing"), "exit": failure["exit"], "output": failure["summary"]})
                    continue
                live = [m for m in machines if m.get("state") not in ("destroyed", "destroying")]
                bad = [m.get("id") for m in live if m.get("state") != "started" or any(k.get("status") != "passing" for k in m.get("checks") or [])]
                ok = bool(live) and not bad
                results.append({"name": check.get("name", "checks_passing"), "exit": 0 if ok else 1,
                                "output": "all machines started and passing" if ok else f"not healthy: {bad or 'no machines'}"})
        failed = [r["name"] for r in results if r["exit"] != 0]
        if failed:
            return c.errored(f"{len(failed)} of {len(results)} post-conditions failed: {', '.join(failed)}", data={"checks": results})
        return c.result(0, "ran", f"{len(results)} post-conditions hold", {"checks": results})

    def reap_plan(self, target, args):
        with self._fly(target) as env:
            machines, failure = self._machines(target, env)
        if failure:
            return failure
        return self._reap_report(target, machines)[0]

    def _reap_report(self, target, machines):
        grace, stopped_after = int(target.get("ttl_grace_s", 300)), int(target.get("stopped_max_s", 600))
        if grace < 60:
            raise c.ContractError("bad_target", "ttl_grace_s must be at least 60: with no grace a Machine that just passed its TTL mid-work is destroyed.")
        now, reap, untagged = self.now(), [], []
        for m in machines:
            why = reason_to_reap(m, now, grace, stopped_after)
            if why:
                reap.append({"id": m.get("id"), "why": why})
            elif TTL_KEY not in ((m.get("config") or {}).get("metadata") or {}) and m.get("state") not in ("destroyed", "destroying"):
                untagged.append(m.get("id"))
        data = {"reap": reap, "untagged_not_touched": untagged, "dry_run": True}
        summary = f"{len(reap)} machines to reap; {len(untagged)} without {TTL_KEY} metadata are reported only"
        return c.result(0, "ran" if reap else "clean", summary, data), reap

    # write verbs ---------------------------------------------------------------------------
    def apply(self, target, args):
        plan_hash = args.get("plan_hash")
        if not isinstance(plan_hash, str) or not plan_hash:
            raise c.ContractError("bad_args", "apply needs args.plan_hash from a plan of the same input")
        if "batch" in args:
            argv, command, size = self._batch_argv(target, args["batch"])
            full = [target.get("fly", "fly"), *argv, "-a", target["app"]] + (["--"] + command if command else [])
            if c.digest(full) != plan_hash:
                raise c.ContractError("plan_changed", "plan changed: this batch no longer matches the plan that was approved. Fix: run plan again.")
            with self._fly(target) as env:
                # `-a` must come before `--`; everything after it is the Machine's command.
                code, out, err = c.run_cmd(full, env=env, timeout=int(args["batch"]["ttl_seconds"]) + 60, hint=HINT)
            data = {"mode": "batch", "argv": full, "output": c.clip(out, 8000)}
            if code != 0:
                return c.errored(f"fly machine run failed ({code}): {c.clip(err, 2000).strip()}", exit=code, data=data)
            return c.result(0, "ran", f"batch Machine {args['batch']['name']} ran and was auto-destroyed", data)
        config = args.get("config")
        if not isinstance(config, str) or not os.path.isabs(config) or not os.path.isfile(config):
            raise c.ContractError("bad_args", "apply needs args.config (absolute path of a fly.toml) or args.batch")
        with open(config, "rb") as f:
            raw = f.read()
        if c.digest(raw) != plan_hash:
            raise c.ContractError("plan_changed", "plan changed: the fly.toml is not the one that was planned. Fix: run plan again.")
        with self._fly(target) as env:
            code, out, err = self._call(target, env, ["deploy", "-c", config, "--ha=false"], timeout=900)
        data = {"mode": "deploy", "output": c.clip(out, 8000)}
        if code != 0:
            return c.errored(f"fly deploy failed ({code}): {c.clip(err, 2000).strip()}", exit=code, data=data)
        return c.result(0, "ran", f"deployed {target['app']}", data)

    def exec(self, target, args):
        _, ident = self._machine(args)
        argv = args.get("argv")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            raise c.ContractError("bad_args", "args.argv must be a non-empty array of strings")
        with self._fly(target) as env:
            code, out, err = self._call(target, env, ["machine", "exec", ident, shlex.join(argv)], timeout=120)
        data = {"exit": code, "stdout": c.clip(out), "stderr": c.clip(err, 4000)}
        if code != 0:
            return c.errored(f"command exited {code} on machine {ident}", exit=code, data=data)
        return c.result(0, "ran", f"command exited 0 on machine {ident}", data)

    def scale(self, target, args):
        count, size = args.get("count"), args.get("vm_size")
        if (count is None) == (size is None):
            raise c.ContractError("bad_args", "scale takes exactly one of args.count or args.vm_size")
        if count is not None:
            cap = int(target.get("max_count", 1))
            if type(count) is not int or count < 0:
                raise c.ContractError("bad_args", "args.count must be a non-negative integer")
            if count > cap:
                raise c.ContractError("bound_exceeded", f"count {count} is above target {target['name']!r}'s max_count {cap}.")
            argv = ["scale", "count", str(count), "--yes"]
        else:
            if size not in (target.get("allowed_sizes") or []):
                raise c.ContractError("bound_exceeded", f"vm_size {size!r} is not in target {target['name']!r}'s allowed_sizes {target.get('allowed_sizes') or []}.")
            argv = ["scale", "vm", size]
        with self._fly(target) as env:
            code, out, err = self._call(target, env, argv, timeout=120)
        if code != 0:
            return c.errored(f"fly scale failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"scaled {target['app']}: {' '.join(argv[1:3])}", {"output": c.clip(out, 4000)})

    def restart(self, target, args):
        _, ident = self._machine(args)
        with self._fly(target) as env:
            code, out, err = self._call(target, env, ["machine", "restart", ident], timeout=120)
        if code != 0:
            return c.errored(f"fly machine restart failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"machine {ident} restarted", {"output": c.clip(out, 4000)})

    def destroy(self, target, args):
        kind, ident = self._machine(args, ("machine", "volume"))
        argv = ["machine", "destroy", ident, "--force"] if kind == "machine" else ["volumes", "destroy", ident, "--yes"]
        with self._fly(target) as env:
            code, out, err = self._call(target, env, argv, timeout=120)
        if code != 0:
            return c.errored(f"fly {argv[0]} destroy failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"{kind} {ident} destroyed", {"destroyed": args["resource"]})

    def reap(self, target, args):
        with self._fly(target) as env:
            machines, failure = self._machines(target, env)
            if failure:
                return failure
            report, reap = self._reap_report(target, machines)
            destroyed, failed = [], []
            for item in reap:
                code, _, err = self._call(target, env, ["machine", "destroy", item["id"], "--force"], timeout=120)
                (destroyed if code == 0 else failed).append(item["id"])
        data = dict(report["data"], dry_run=False, destroyed=destroyed, failed=failed)
        if failed:
            return c.errored(f"reaped {len(destroyed)}, failed to destroy {len(failed)}: {', '.join(failed)}", data=data)
        return c.result(0, "ran" if destroyed else "clean", f"reaped {len(destroyed)} machines", data)
