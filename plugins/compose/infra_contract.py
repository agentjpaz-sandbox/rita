"""The infra provider contract (see CONTRACT.md). Standard library only.

This file is the single source: plugins/fake-infra/infra_contract.py. The copies in plugins/k3s and
plugins/fly must stay byte-identical (tests/e2e/scenarios-infra checks it). Nothing here touches
the wire protocol; that is shim.py.
"""
import hashlib
import json
import os
import re
import subprocess

READ_VERBS = ("list", "status", "logs", "plan", "cost", "verify")
WRITE_VERBS = ("apply", "exec", "scale", "restart", "destroy")
VERBS = ("list", "status", "logs", "plan", "apply", "exec", "scale", "restart", "destroy", "cost", "verify")
STATES = ("ran", "clean", "skipped", "errored")
RESOURCE_RE = re.compile(r"[a-z][a-z0-9]{0,40}/[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?")
NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
MAX_OUTPUT = 65536


class ContractError(Exception):
    """A refusal decided before (or instead of) touching the backend. Becomes an error reply."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class MissingBinary(Exception):
    def __init__(self, binary, hint):
        super().__init__(binary)
        self.binary, self.hint = binary, hint


def digest(value):
    """sha256 of the canonical JSON of a value (or of the bytes/str itself)."""
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode()
    else:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def result(exit, state, summary, data=None):
    if state not in STATES:
        raise ValueError(f"state {state!r} is not one of {STATES}")
    return {"exit": int(exit), "state": state, "summary": summary, "data": data if data is not None else {}}


def errored(summary, exit=1, data=None):
    return result(exit if exit else 1, "errored", summary, data)


def clip(text, limit=MAX_OUTPUT):
    """Bound output that travels back to a session: keep the tail."""
    text = text or ""
    return text if len(text) <= limit else "[clipped]\n" + text[-limit:]


def run_cmd(argv, env=None, stdin=None, timeout=30, hint=""):
    """Run one backend command. Returns (exit, stdout, stderr). Never a shell, never ambient env.

    The child sees PATH and HOME plus `env`. A missing binary raises MissingBinary, which dispatch
    reports as `errored` (never skipped, never a pass). A timeout is exit 124.
    """
    child_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/")}
    child_env.update(env or {})
    try:
        # The plugin's own stdin is the wire protocol: a child must never inherit it.
        feed = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        done = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              timeout=timeout, check=False, env=child_env, **feed)
    except FileNotFoundError:
        raise MissingBinary(argv[0], hint) from None
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} timed out after {timeout}s"
    return done.returncode, done.stdout, done.stderr


def required_grant(target, verb, resource):
    """The grant a call needs at the provider's floor, or None. The core may ask for more, never less."""
    name, tags = target["name"], target.get("tags") or []
    if verb == "destroy":
        return f"infra:{name}:destroy:{resource}"
    if "prod" in tags or "dev" not in tags:  # missing tags are never headroom
        return f"infra:{name}"
    return None


def write_gate(provider, target, verb, resource):
    """Refuse a write unless the core confirms the grant is active. Returns the grant used, or None.

    The grant is checked with the core over the `grants.check` api callback. Nothing in `args` can
    stand in for it: a caller cannot hand itself a grant. With no core attached the write is refused.
    """
    need = required_grant(target, verb, resource)
    if need is None:
        return None
    tags = ",".join(target.get("tags") or []) or "none"
    what = f"{verb} on target {target['name']!r} (tags: {tags}) is a write and needs the grant {need!r}."
    if provider.api is None:
        raise ContractError("grant_required", f"{what} Fix: run it through rita (`rita plugin invoke` or `rita deploy`), which asks the operator.")
    try:
        answer = provider.api("grants.check", {"name": need, "reason": f"{provider.name} {verb} {resource or ''} on {target['name']}".replace("  ", " ")})
    except Exception as e:  # no answer is no grant
        raise ContractError("grant_required", f"{what} The core could not confirm it ({e}).") from None
    if isinstance(answer, dict) and answer.get("active") is True and answer.get("id"):
        return {"id": answer["id"], "name": need}
    request = answer.get("request") if isinstance(answer, dict) else None
    raise ContractError(
        "grant_required",
        f"{what} Fix: only the operator can approve it: they run `rita grant approve {request or need}` in their own terminal. "
        "`plan` is always allowed.",
    )


class Provider:
    """Base class. A provider implements one method per verb: def <verb>(self, target, args) -> result()."""

    name = "provider"
    kind = "none"
    extra_reads = ()   # provider extras with read semantics
    extra_writes = ()  # provider extras that go through the same write gate
    api = None         # set by the shim: api(verb, args) -> value (grants, secrets, config)
    enforce_write_gate = True  # only the seeded-red test turns this off

    def actions(self):
        return VERBS + tuple(self.extra_reads) + tuple(self.extra_writes)

    def is_write(self, action):
        return action in WRITE_VERBS or action in self.extra_writes


def resolve_target(provider, args, targets):
    name = args.get("target")
    if not isinstance(name, str) or not name:
        raise ContractError("bad_args", "args.target is required: no target, no call.")
    target = (targets or {}).get(name)
    if not isinstance(target, dict):
        raise ContractError("unknown_target", f"unknown target {name!r}. Fix: add it to the profile's targets for {provider.name}.")
    target = dict(target, name=name)
    if target.get("kind") != provider.kind:
        raise ContractError("wrong_kind", f"target {name!r} is kind {target.get('kind')!r}; this provider manages {provider.kind!r}.")
    if not isinstance(target.get("tags", []), list):
        raise ContractError("bad_target", f"target {name!r}: tags must be a list.")
    return target


def dispatch(provider, action, args, targets):
    """Run one action under the contract. Returns a result dict with a receipt, or raises ContractError."""
    if action not in provider.actions():
        raise ContractError("unknown_action", f"{provider.name} has no action {action!r}")
    if not isinstance(args, dict):
        raise ContractError("bad_args", "args must be an object")
    target = resolve_target(provider, args, targets)
    resource = args.get("resource")
    if resource is not None and (not isinstance(resource, str) or not RESOURCE_RE.fullmatch(resource)):
        raise ContractError("bad_args", "args.resource must be kind/name, for example deployment/web")
    grant = None
    if provider.is_write(action):
        if action == "destroy" and resource is None:
            raise ContractError("bad_args", "destroy needs args.resource (one exact kind/name)")
        if provider.enforce_write_gate:
            grant = write_gate(provider, target, action, resource)
    try:
        out = getattr(provider, action.replace("-", "_"))(target, args)
    except MissingBinary as e:
        out = errored(f"{e.binary} is not installed or not on PATH. Fix: {e.hint}", exit=127)
    if not (isinstance(out, dict) and out.get("state") in STATES and isinstance(out.get("exit"), int)):
        raise ContractError("provider_bug", f"{provider.name}.{action} returned no contract result")
    if out["state"] == "errored" and out["exit"] == 0:
        out["exit"] = 1
    receipt = {
        "v": 1, "provider": provider.name, "target": target["name"], "verb": action, "resource": resource,
        "args_sha256": digest(args), "exit": out["exit"], "state": out["state"],
        "grant_id": grant["id"] if grant else None, "result_sha256": digest(out["data"]),
    }
    receipt["id"] = digest(receipt)
    out["receipt"] = receipt
    return out
