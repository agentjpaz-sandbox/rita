#!/usr/bin/env python3
"""The review plugin's wire shim: the ONLY file that touches wire protocol v1 and the core's api.

Actions (proto/README.md, "Invoke"): `run` and `verify_receipt`, so the audit record reads
`review.run` and `review.verify_receipt`. The plugin subscribes to no events.

What comes from the core, and nothing else does:
- config: this plugin's [config.review] profile section (`config.get`);
- signing: the secret `review-signing-key` (an ed25519 key) stays in the core. The plugin asks the
  core for its public key (`secrets.public_key`) and for each signature (`secrets.sign`, audited by
  name); it never sees the key bytes. The profile marks the key sign-only, so even a reveal is
  refused. A key file named in the operator's config is the by-hand alternative;
- metering: one `meter.record` per model call.

Everything else lives in rita_review/ as plain functions.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import rita_sdk as rita
except ImportError:  # run by hand from a checkout: the core puts the SDK on PYTHONPATH itself
    sys.path.insert(1, os.path.join(HERE, "..", "..", "sdk", "python"))
    import rita_sdk as rita

from rita_review import actions  # noqa: E402

SIGNING_SECRET = "review-signing-key"
# Arguments that choose the key, the model or how strict the rules are.
OPERATOR_ONLY = {"signing_key_path", "signer", "model", "registry_path", "levers", "profile", "anchor", "style_blocking", "receipts_dir"}


def _config():
    value = rita.api.config()
    return value if isinstance(value, dict) else {}


class CoreSigner:
    """A signer whose key lives in the core: `secrets.sign` signs, the key never comes back."""

    backend = "core"

    def __init__(self, handle, public_key):
        self._handle, self._public = handle, public_key

    def public_key(self):
        return self._public

    def sign(self, message):
        reply = rita.api.sign(self._handle, message)
        return bytes.fromhex(reply["signature_hex"])


def _core_signer():
    """The core-held signing key, or None when no backend has it."""
    try:
        handle = rita.api.secret(SIGNING_SECRET)
        public = rita.api.public_key(handle)
    except rita.ApiError as e:
        if e.code == "bad_request":
            raise actions.ActionError("bad_request", f"the secret {SIGNING_SECRET!r} is not an ed25519 key: {e.message}") from e
        return None
    return CoreSigner(handle, bytes.fromhex(public["public_key_hex"]))


def _meter(config):
    """Record each model call with the core. The model is the alias the profile binds to the
    request's kind, or the engine's own name (`fake`) when there is no binding."""
    aliases = config.get("models") if isinstance(config.get("models"), dict) else {}
    calls = []

    def record(request, reply):
        alias = str(aliases.get(request.kind) or reply.model or request.kind)
        try:
            rita.api.meter(alias, input_tokens=reply.input_tokens or 0, output_tokens=reply.output_tokens or 0, purpose=f"review:{request.role}:{request.agent}")
            calls.append(alias)
        except rita.ApiError as e:
            print(f"review: meter.record failed: {e}", file=sys.stderr)

    return record, calls


def _guard(fn):
    def wrapped(args):
        try:
            return fn(args if isinstance(args, dict) else {})
        except actions.ActionError as e:
            raise rita.ActionError(e.code, e.message) from e

    return wrapped


@rita.action("run")
@_guard
def run(args):
    config = _config()
    record, calls = _meter(config)
    if os.environ.get("RITA_PLUGIN"):
        # Under the core the caller may be the agent whose change is under review. It names the
        # subject; what could loosen the review is the operator's to set, in the profile.
        refused = sorted(OPERATOR_ONLY & set(args))
        if refused or ("fake_script" in args and config.get("model") != "fake"):
            raise actions.ActionError(
                "bad_request",
                f"{', '.join(refused) or 'fake_script'} cannot be set by the caller. Fix: the operator sets it under [config.review] in the profile.",
            )
    result = actions.run(args, config, core_signer=_core_signer, on_model_call=record)
    result["metered_calls"] = len(calls)
    return result


@rita.action("verify_receipt")
@_guard
def verify_receipt(args):
    return actions.verify_receipt(args, _config())


if __name__ == "__main__":
    rita.run()
