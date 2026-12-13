"""The infra provider conformance suite (plugins/fake-infra/CONTRACT.md). Every provider runs it.

check(sandbox) returns a list of failures; an empty list means the provider conforms. It talks to the
provider only over the wire, so it holds for a provider in any language.
"""
from harness import READ_VERBS, VERBS, WRITE_VERBS

RESULT_KEYS = {"exit", "state", "summary", "data", "receipt"}
STATES = ("ran", "clean", "skipped", "errored")


def _code(reply):
    return (reply.get("error") or {}).get("code")


def check(sb):
    fails = []

    def expect(cond, message):
        if not cond:
            fails.append(f"{sb.plugin}: {message}")

    # 1. The manifest declares every verb, and exactly the write verbs as writes.
    actions = sb.manifest().get("actions", {})
    for verb in VERBS:
        expect(verb in actions, f"plugin.toml does not declare the action {verb}")
        expect(actions.get(verb, {}).get("writes", False) is (verb in WRITE_VERBS), f"plugin.toml: {verb} has the wrong `writes` flag")
    extra_writes = [a for a, spec in actions.items() if spec.get("writes") and a not in VERBS]

    # 2. No target, no call.
    expect(_code(sb.invoke("list", {})) == "bad_args", "a call with no target is not refused with bad_args")
    expect(_code(sb.invoke("list", {"target": "nowhere"})) == "unknown_target", "an unknown target is not refused with unknown_target")
    expect(_code(sb.invoke("no-such-verb", {"target": "dev"})) == "unknown_action", "an unknown action is not refused with unknown_action")
    expect(sb.mutations() == 0, "a refused call reached the backend")

    # 3. Read verbs never need a grant, on any target, and return the result shape.
    for verb in READ_VERBS:
        for target in ("prod", "untagged"):
            reply = sb.invoke(verb, dict(sb.sample[verb], target=target))
            expect(_code(reply) != "grant_required", f"{verb} on {target} asked for a grant; read verbs never do")
            result = reply.get("result")
            if result is None:
                expect(False, f"{verb} on {target} returned no result: {reply}")
                continue
            expect(set(result) == RESULT_KEYS, f"{verb}: result keys are {sorted(result)}")
            expect(result.get("state") in STATES, f"{verb}: state {result.get('state')!r}")
            expect((result.get("state") == "errored") == (result.get("exit") != 0), f"{verb}: exit {result.get('exit')} with state {result.get('state')}")
            receipt = result.get("receipt") or {}
            expect(receipt.get("verb") == verb and receipt.get("target") == target and receipt.get("id"), f"{verb}: receipt does not name the call")
    # 4. `plan` is always safe: nothing above changed the backend.
    expect(sb.mutations() == 0, "a read verb (plan included) changed the backend")

    # 5. Write verbs on a prod target, or a target with no dev tag, are refused while no grant is active.
    #    A grant comes from the core (grants.check). Nothing in the arguments can stand in for one.
    for verb in list(WRITE_VERBS) + extra_writes:
        for target in ("prod", "untagged"):
            args = dict(sb.sample[verb], target=target)
            if verb == "apply":
                args["plan_hash"] = sb.plan_hash(target)
            for label, extra in (("no grant", {}), ("a grant id forged in the arguments", {"grant_id": "g-forged", "grant_name": f"infra:{target}"})):
                reply = sb.invoke(verb, dict(args, **extra))
                expect(_code(reply) == "grant_required", f"{verb} on {target} with {label} was not refused (got {_code(reply) or 'a result'})")
    expect(any(v == "grants.check" and a.get("name") == "infra:prod" for v, a in sb.api_calls), "the provider never asked the core for the grant infra:prod")
    expect(sb.mutations() == 0, "a refused write reached the backend")

    # 6. destroy needs a grant that names the exact resource, on every target (dev included).
    resource = sb.sample["destroy"]["resource"]
    for target in ("dev", "prod"):
        base = dict(sb.sample["destroy"], target=target)
        for label, active in (("no grant", set()), ("only the target-wide grant", {f"infra:{target}"}),
                              ("a grant for another resource", {f"infra:{target}:destroy:{resource}x"})):
            sb.grants = active
            expect(_code(sb.invoke("destroy", base)) == "grant_required", f"destroy on {target} with {label} was not refused")
    sb.grants = set()
    expect(sb.mutations() == 0, "a refused destroy reached the backend")

    # 7. apply refuses a plan_hash that is not this plan's, even with the grant active.
    sb.grants = {"infra:prod"}
    reply = sb.invoke("apply", dict(sb.sample["apply"], target="prod", plan_hash="0" * 64))
    expect(_code(reply) == "plan_changed", f"apply with a stale plan_hash was not refused with plan_changed (got {_code(reply) or 'a result'})")
    reply = sb.invoke("apply", dict(sb.sample["apply"], target="prod"))
    expect(_code(reply) in ("bad_args", "plan_changed"), "apply with no plan_hash was not refused")
    expect(sb.mutations() == 0, "a refused apply reached the backend")

    # 8. With the grant active the write goes through, and the receipt carries the core's grant id.
    for verb in WRITE_VERBS:
        if verb == "destroy":
            continue
        args = dict(sb.sample[verb], target="prod")
        if verb == "apply":
            args["plan_hash"] = sb.plan_hash("prod")
        reply = sb.invoke(verb, args)
        expect("result" in reply, f"{verb} on prod with the grant active did not run: {reply.get('error')}")
        expect(str((reply.get("result") or {}).get("receipt", {}).get("grant_id", "")).startswith("g-"), f"{verb}: the receipt does not carry the grant id")
    sb.grants = {f"infra:prod:destroy:{resource}"}
    reply = sb.invoke("destroy", dict(sb.sample["destroy"], target="prod"))
    expect("result" in reply, f"destroy with the exact-resource grant active did not run: {reply.get('error')}")
    expect(sb.mutations() > 0, "granted writes never reached the backend")
    return fails
