#!/usr/bin/env python3
"""The conformance plugin, written with the Python SDK. Its behaviour is fixed by proto/README.md."""
import rita_sdk as rita


@rita.on("session_start")
def loaded(event):
    return rita.context("conformance plugin loaded")


@rita.on("prompt")
def decide(event):
    return rita.route("fast", kind="build", reason="rule: conformance", confidence=0.75, layer="rule")


@rita.on("pre_tool")
def check(event):
    cmd = event.command
    if "conformance-deny" in cmd:
        return rita.deny("denied by conformance", rule="conf-deny", fix="do something else")
    if "conformance-grant" in cmd:
        return rita.deny("needs a grant", rule="conf-grant", grant="conf")
    if "conformance-config" in cmd:
        return rita.context(f"greeting={rita.api.config('greeting')}")
    if "conformance-secret" in cmd:
        try:
            return rita.context(f"handle={rita.api.secret('api-token')}")
        except rita.ApiError as e:
            return rita.context(f"error={e.code}")
    if "conformance-sign" in cmd:
        try:
            return rita.context(f"signed={rita.api.sign('secret://signing-key', b'conformance')['key_id']}")
        except rita.ApiError as e:
            return rita.context(f"error={e.code}")
    if "conformance-mask" in cmd:
        try:
            return rita.context("masked=" + ",".join(rita.api.mask_tokens([("EMAIL", "User@Example.com")])))
        except rita.ApiError as e:
            return rita.context(f"error={e.code}")
    if "conformance-store" in cmd:
        rita.api.store_put("k", {"n": 1})
        return rita.context(f"stored={rita.api.store_get('k')['n']}")
    if "conformance-meter" in cmd:
        rita.api.meter("fast", input_tokens=1000, output_tokens=10, purpose="conformance")
        return rita.context("metered")
    if "conformance-crash" in cmd:
        raise RuntimeError("seeded crash")
    if "conformance-decision" in cmd and event.decision:
        return rita.context(f"route={event.decision['route']}")
    return None


@rita.action("status")
def status(args):
    target = args.get("target", "dev")
    if target == "nowhere":
        raise rita.ActionError("unknown_target", "unknown target 'nowhere'")
    return {"target": target, "state": "ok"}


if __name__ == "__main__":
    rita.run()
