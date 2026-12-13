"""The compose provider: one machine, Docker Compose. It builds `docker compose` command lines for the
contract verbs. This is the provider behind `rita deploy single`.

Rules that hold for every call:
  * `-p <target.project>` is on every call; the ambient project is never used.
  * argv arrays only; `exec` runs with `-T` (no terminal).
  * Never issued: `down`, `-v`/`--volumes`, `--remove-orphans`, `system prune`. Volumes hold the audit record.
  * A compose file that publishes a port, or asks for privileges, is flagged by `plan` and refused by `apply`.
"""
import json
import os
import re
import urllib.request

import infra_contract as c

HINT = "install Docker with the compose plugin (`docker compose version` must work), or set the target's `docker` to its path."
FLAGS = (
    ("published port", re.compile(r"^\s*(ports:|published:)", re.M)),
    ("privileged", re.compile(r"^\s*privileged:\s*true\s*$", re.M)),
    ("added capability", re.compile(r"^\s*cap_add:", re.M)),
    ("docker socket", re.compile(r"docker\.sock")),
)


def flags_of(rendered):
    return [name for name, pattern in FLAGS if pattern.search(rendered)]


def parse_ps(text):
    """`docker compose ps --format json` prints an array (older) or one object per line (newer)."""
    text = text.strip()
    if not text:
        return []
    try:
        value = json.loads(text)
        return value if isinstance(value, list) else [value]
    except ValueError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]


class ComposeProvider(c.Provider):
    name = "compose"
    kind = "compose"

    def _base(self, target, file=None):
        project = target.get("project")
        if not isinstance(project, str) or not c.NAME_RE.fullmatch(project):
            raise c.ContractError("bad_target", f"target {target['name']!r} needs an explicit `project` (lowercase name).")
        return [target.get("docker", "docker"), "compose", "-p", project] + (["-f", file] if file else [])

    def _run(self, argv, timeout=60):
        return c.run_cmd(argv, timeout=timeout, hint=HINT)

    @staticmethod
    def _service(args):
        resource = args.get("resource")
        if resource is None:
            raise c.ContractError("bad_args", "args.resource is required (service/<name>)")
        kind, name = resource.split("/", 1)
        if kind != "service" or not c.NAME_RE.fullmatch(name):
            raise c.ContractError("forbidden", f"{resource!r}: this provider manages service/<name> only. Volumes and networks are never touched.")
        return name

    def _file(self, target, args):
        directory = args.get("dir") or target.get("dir")
        if not isinstance(directory, str) or not os.path.isabs(directory):
            raise c.ContractError("bad_args", "args.dir (or the target's `dir`) must be the absolute path of a directory holding compose.yaml")
        file = os.path.join(directory, "compose.yaml")
        if not os.path.isfile(file):
            raise c.ContractError("bad_args", f"{file} does not exist")
        return file

    def _render(self, target, args):
        file = self._file(target, args)
        code, out, err = self._run(self._base(target, file) + ["config"])
        if code != 0 or not out.strip():
            return file, None, c.errored(f"docker compose config failed ({code}): {c.clip(err, 2000).strip()}", exit=code or 1)
        return file, out, None

    def _ps(self, target):
        code, out, err = self._run(self._base(target) + ["ps", "--all", "--format", "json"])
        if code != 0:
            return None, c.errored(f"docker compose ps failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        try:
            rows = parse_ps(out)
        except ValueError:
            return None, c.errored("docker compose ps returned output that is not JSON")
        return [{"service": r.get("Service"), "state": r.get("State"), "health": r.get("Health") or ""} for r in rows], None

    # read verbs ----------------------------------------------------------------------------
    def list(self, target, args):
        rows, failure = self._ps(target)
        if failure:
            return failure
        return c.result(0, "ran", f"{len(rows)} services in project {target['project']}",
                        {"resources": sorted(f"service/{r['service']}" for r in rows), "services": rows})

    def status(self, target, args):
        name = self._service(args)
        rows, failure = self._ps(target)
        if failure:
            return failure
        row = next((r for r in rows if r["service"] == name), None)
        if row is None:
            return c.errored(f"service {name} does not exist in project {target['project']}")
        if row["state"] != "running" or row["health"] not in ("", "healthy"):
            return c.errored(f"service/{name} is {row['state']} {row['health']}".strip(), data=row)
        return c.result(0, "ran", f"service/{name} is running {row['health']}".strip(), row)

    def logs(self, target, args):
        name = self._service(args)
        tail = args.get("tail", 100)
        if type(tail) is not int or not 1 <= tail <= 500:
            raise c.ContractError("bad_args", "args.tail must be an integer from 1 to 500")
        code, out, err = self._run(self._base(target) + ["logs", "--no-color", "--tail", str(tail), name])
        if code != 0:
            return c.errored(f"docker compose logs failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        lines = c.clip(out).splitlines()
        return c.result(0, "ran", f"{len(lines)} lines from service/{name}", {"lines": lines, "masked": False})

    def plan(self, target, args):
        file, rendered, failure = self._render(target, args)
        if failure:
            return failure
        rows, failure = self._ps(target)
        if failure:
            return failure
        code, out, err = self._run(self._base(target, file) + ["config", "--services"])
        wanted = sorted(out.split()) if code == 0 else []
        running = sorted(r["service"] for r in rows if r["state"] == "running")
        flags = flags_of(rendered)
        data = {"plan_hash": c.digest(rendered), "flags": flags, "services": wanted, "running": running,
                "diff": "".join(f"+ start service {s}\n" for s in wanted if s not in running),
                "note": "Compose has no server-side diff: apply recreates only the services whose configuration changed."}
        note = f" Flags: {', '.join(flags)}." if flags else ""
        return c.result(0, "ran", f"{len(wanted)} services wanted, {len(running)} running; apply with plan_hash {data['plan_hash'][:12]}.{note}", data)

    def cost(self, target, args):
        return c.errored("resource use is not measured by this provider yet; an unknown is not reported as zero.")

    def verify(self, target, args):
        checks = target.get("verify") or []
        if not checks:
            return c.errored("no post-conditions are registered for this target; \"the container is up\" is not one. Fix: add `verify` checks to the target.")
        results = []
        for check in checks:
            kind, label = check.get("kind"), check.get("name", check.get("kind"))
            if kind == "healthy":
                rows, failure = self._ps(target)
                bad = ["ps failed"] if failure else [r["service"] for r in rows if r["state"] != "running" or r["health"] not in ("", "healthy")]
                code = 1 if bad or not rows else 0
                out = f"not healthy: {bad or 'no services'}" if code else f"{len(rows)} services running"
            elif kind == "exec":
                code, out, err = self._run(self._base(target) + ["exec", "-T", str(check.get("service"))] + [str(a) for a in check.get("argv") or []], timeout=60)
                out = out or err
            elif kind == "http":
                url = str(check.get("url", ""))
                if not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}/[\w./-]*", url):
                    code, out = 2, "an http check may only name http://127.0.0.1:<port>/..."
                else:
                    try:
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        body = opener.open(url, timeout=5).read(4096).decode(errors="replace")
                        code = 0 if str(check.get("contains", "")) in body else 1
                        out = body
                    except OSError as e:
                        code, out = 1, str(e)
            else:
                code, out = 2, f"unknown check kind {kind!r}"
            results.append({"name": label, "kind": kind, "exit": code, "output": c.clip(out or "", 300).strip()})
        failed = [r["name"] for r in results if r["exit"] != 0]
        if failed:
            return c.errored(f"{len(failed)} of {len(results)} post-conditions failed: {', '.join(failed)}", data={"checks": results})
        return c.result(0, "ran", f"{len(results)} post-conditions hold", {"checks": results})

    # write verbs ---------------------------------------------------------------------------
    def apply(self, target, args):
        plan_hash = args.get("plan_hash")
        if not isinstance(plan_hash, str) or not plan_hash:
            raise c.ContractError("bad_args", "apply needs args.plan_hash from a plan of the same directory")
        file, rendered, failure = self._render(target, args)
        if failure:
            return failure
        if c.digest(rendered) != plan_hash:
            raise c.ContractError("plan_changed", "plan changed: the compose file no longer renders to the plan that was approved. Fix: run plan again and review it.")
        flags = flags_of(rendered)
        if flags:
            raise c.ContractError("forbidden", f"the compose file has: {', '.join(flags)}. Fix: remove it; rita binds 127.0.0.1 itself and needs no published port or privilege.")
        timeout = max(10, min(int(target.get("wait_timeout_s", 120)), 900))
        code, out, err = self._run(self._base(target, file) + ["up", "-d", "--wait", "--wait-timeout", str(timeout)], timeout=timeout + 60)
        data = {"plan_hash": plan_hash, "output": c.clip(out + err, 4000)}
        if code != 0:
            return c.errored(f"docker compose up failed ({code}): {c.clip(err, 2000).strip()}", exit=code, data=data)
        return c.result(0, "ran", f"project {target['project']} is up and healthy", data)

    def exec(self, target, args):
        name = self._service(args)
        argv = args.get("argv")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            raise c.ContractError("bad_args", "args.argv must be a non-empty array of strings (no shell string)")
        code, out, err = self._run(self._base(target) + ["exec", "-T", name] + argv, timeout=120)
        data = {"exit": code, "stdout": c.clip(out), "stderr": c.clip(err, 4000)}
        if code != 0:
            return c.errored(f"command exited {code} in service/{name}", exit=code, data=data)
        return c.result(0, "ran", f"command exited 0 in service/{name}", data)

    def scale(self, target, args):
        name = self._service(args)
        n = args.get("replicas")
        if type(n) is not int or n < 0:
            raise c.ContractError("bad_args", "args.replicas must be a non-negative integer")
        if n > 1:
            raise c.ContractError("bound_exceeded", "replicas above 1 are not possible here: one SQLite store, one machine.")
        code, out, err = self._run(self._base(target) + (["start", name] if n else ["stop", name]), timeout=120)
        if code != 0:
            return c.errored(f"docker compose {'start' if n else 'stop'} failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"service/{name} {'started' if n else 'stopped'}", {"replicas": n})

    def restart(self, target, args):
        name = self._service(args)
        code, out, err = self._run(self._base(target) + ["restart", name], timeout=120)
        if code != 0:
            return c.errored(f"docker compose restart failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"service/{name} restarted", {})

    def destroy(self, target, args):
        name = self._service(args)
        code, out, err = self._run(self._base(target) + ["rm", "--stop", "--force", name], timeout=120)
        if code != 0:
            return c.errored(f"docker compose rm failed ({code}): {c.clip(err, 2000).strip()}", exit=code)
        return c.result(0, "ran", f"service/{name} removed (its volumes are kept)", {"destroyed": args["resource"]})
