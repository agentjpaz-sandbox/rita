"""The plugin's two actions as plain functions: arguments in, a JSON-able result out.

No wire protocol here: main.py (the shim) and the command line both call these.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Callable, Mapping

from . import exitcodes, receipt as receipt_mod, registry as registry_mod, signer as signer_mod
from .canonical import sha256_hex
from .model import ChildProcessModel, FakeModel, Model, ModelReply, ModelRequest
from .pipeline import Hooks, ReviewInput, run_review

ACTIONS = ("run", "verify_receipt")


class ActionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def _text(args: Mapping[str, Any], key: str, default: str = "") -> str:
    value = args.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ActionError("bad_request", f"`{key}` must be a string")
    return value


def _read_text(path: str, what: str) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ActionError("bad_request", f"cannot read {what} {path}: {e}") from e


def git_diff(checkout: str, base_sha: str, head_sha: str) -> str:
    """The diff of head against its merge base with base, from exact commit ids only."""
    for name, sha in (("base_sha", base_sha), ("head_sha", head_sha)):
        if not sha or not all(c in "0123456789abcdef" for c in sha) or len(sha) < 7:
            raise ActionError("bad_request", f"`{name}` must be a commit id to diff a checkout")
    argv = ["git", "-C", checkout, "diff", "--no-ext-diff", "--no-textconv", "--no-color", f"{base_sha}...{head_sha}", "--"]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ActionError("bad_request", f"git diff failed: {e}") from e
    if done.returncode != 0:
        raise ActionError("bad_request", f"git diff failed: {done.stderr.decode(errors='replace').strip()[:300]}")
    return done.stdout.decode("utf-8", errors="surrogateescape").encode("utf-8", errors="replace").decode("utf-8")


def _diff(args: Mapping[str, Any]) -> str | None:
    given = [k for k in ("diff", "diff_path") if args.get(k) is not None]
    if len(given) > 1:
        raise ActionError("bad_request", "give `diff` or `diff_path`, not both")
    if "diff" in given:
        return _text(args, "diff")
    if "diff_path" in given:
        return _read_text(_text(args, "diff_path"), "the diff")
    return None


def _model(args: Mapping[str, Any], config: Mapping[str, Any]) -> Model:
    name = args.get("model", config.get("model", "child"))
    if name == "fake":
        script = args.get("fake_script") or {}
        if not isinstance(script, dict) or not all(isinstance(v, list) for v in script.values()):
            raise ActionError("bad_request", "`fake_script` maps an agent to a list of canned answers")
        # In a script, {"status": "..."} is a reply status (max_turns, timeout, error); anything else is an answer.
        return FakeModel(script={k: [ModelReply(s["status"], error=s.get("error", "")) if isinstance(s, dict) and set(s) <= {"status", "error"} and "status" in s else s for s in v] for k, v in script.items()})
    if name == "child":
        models = config.get("models") or {}
        if not isinstance(models, dict):
            raise ActionError("bad_request", "config `models` maps a model kind (judgment, general) to an alias")
        return ChildProcessModel(program=str(config.get("program", "claude")), models={str(k): str(v) for k, v in models.items()}, cwd=args.get("checkout") or None)
    raise ActionError("bad_request", f"unknown model {name!r}; one of child, fake")


class _Observed:
    """Passes every request through and reports each reply, so the caller can meter it."""

    def __init__(self, inner: Model, on_call: Callable[[ModelRequest, ModelReply], None]):
        self._inner, self._on_call, self.engine = inner, on_call, inner.engine

    def run(self, request: ModelRequest) -> ModelReply:
        reply = self._inner.run(request)
        self._on_call(request, reply)
        return reply


def run(
    args: Mapping[str, Any],
    config: Mapping[str, Any] | None = None,
    *,
    hooks: Hooks | None = None,
    model: Model | None = None,
    core_signer: Callable[[], signer_mod.Signer | None] | None = None,
    on_model_call: Callable[[ModelRequest, ModelReply], None] | None = None,
) -> dict:
    """review.run: review one diff and return the verdict with its signed receipt.

    The signing key is, in order: `signing_key_path` in the arguments, `signing_key_path` in the
    config, then whatever `core_signer()` returns (the shim's signer that asks the core to sign
    with a key the plugin never sees).
    """
    config = config or {}
    if not isinstance(args, Mapping):
        raise ActionError("bad_request", "arguments must be an object")
    head, base = _text(args, "head_sha"), _text(args, "base_sha")
    diff = _diff(args)
    if diff is None:
        if not args.get("checkout"):
            raise ActionError("bad_request", "give `diff`, `diff_path`, or `checkout` with `base_sha` and `head_sha`")
        diff = git_diff(_text(args, "checkout"), base, head)
    backend = str(args.get("signer", config.get("signer", "auto")))
    key_path = args.get("signing_key_path") or config.get("signing_key_path")
    try:
        reg = registry_mod.load(args.get("registry_path") or config.get("registry_path"))
        if key_path:
            signer, key_source = signer_mod.load_signer(str(key_path), backend), "file"
        else:
            signer = core_signer() if core_signer else None
            if signer is None:
                raise ActionError(
                    "no_signing_key",
                    "no signing key. Fix: store one as the secret `review-signing-key` (make it with: python3 -m rita_review keygen <path>), "
                    "or set `signing_key_path` in [config.review].",
                )
            key_source = "core"
    except (registry_mod.RegistryError, signer_mod.SignerError) as e:
        raise ActionError("bad_request", str(e)) from e
    pr = args.get("pr")
    if pr is not None and type(pr) is not int:
        raise ActionError("bad_request", "`pr` must be an integer")
    lenses = args.get("lenses")
    if lenses is not None and (not isinstance(lenses, list) or not all(isinstance(x, str) for x in lenses)):
        raise ActionError("bad_request", "`lenses` must be a list of lens ids")
    timeout = args.get("run_timeout_s")
    if timeout is not None and (type(timeout) is not int or timeout < 1):
        raise ActionError("bad_request", "`run_timeout_s` must be a positive integer")
    model = model or _model(args, config)
    if on_model_call is not None:
        model = _Observed(model, on_model_call)
    outcome = run_review(
        ReviewInput(
            diff=diff, head_sha=head, base_sha=base, repo=_text(args, "repo"), pr=pr,
            tier=_text(args, "tier", str(config.get("tier", "quick"))), lenses=lenses,
            author_session=_text(args, "author_session"), offered_session=args.get("reviewer_session"),
            levers=args.get("levers", config.get("levers")), profile=args.get("profile", config.get("profile")),
            anchor=_text(args, "anchor", str(config.get("anchor", "line"))), run_timeout_s=timeout, parent=args.get("parent"),
            checkout=args.get("checkout") or None, style_blocking=bool(args.get("style_blocking", config.get("style_blocking", True))),
        ),
        model=model, registry=reg, signer=signer, hooks=hooks,
    )  # fmt: skip
    if outcome.exit_code == exitcodes.BAD_REQUEST:
        raise ActionError("bad_request", outcome.error)
    result = {
        "exit_code": outcome.exit_code,
        "exit_meaning": exitcodes.MEANING[outcome.exit_code],
        "complete": bool(outcome.summary.get("complete")),
        "verdict": outcome.verdict,
        "error": outcome.error,
        "receipt": outcome.receipt,
        "summary": outcome.summary,
        "signer_backend": signer.backend,
        "signing_key_source": key_source,
    }
    # The operator's receipt directory (config only, never an argument): every signed receipt is
    # filed there under its digest, which is where the gate's `receipts_dir` reads.
    receipts_dir = config.get("receipts_dir")
    if receipts_dir and outcome.receipt is not None:
        os.makedirs(str(receipts_dir), exist_ok=True)
        filed = os.path.join(str(receipts_dir), f"{outcome.receipt['digest']}.json")
        _write_json(filed, outcome.receipt)
        result["receipt_filed"] = filed
    out_dir = args.get("out_dir")
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        _write_json(os.path.join(out_dir, "summary.json"), outcome.summary)
        receipt_path = os.path.join(out_dir, "receipt.json")
        if outcome.receipt is not None:
            _write_json(receipt_path, outcome.receipt)
            result["receipt_path"] = receipt_path
        elif os.path.exists(receipt_path):
            os.unlink(receipt_path)  # a stale receipt next to a run that produced none would read as its verdict
    return result


def _write_json(path: str, value: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def verify_receipt(args: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict:
    """review.verify_receipt: say whether a receipt may be relied on, and why not."""
    config = config or {}
    if not isinstance(args, Mapping):
        raise ActionError("bad_request", "arguments must be an object")
    receipt = args.get("receipt")
    if receipt is None:
        if not args.get("receipt_path"):
            raise ActionError("bad_request", "give `receipt` or `receipt_path`")
        try:
            receipt = json.loads(_read_text(_text(args, "receipt_path"), "the receipt"))
        except ValueError as e:
            return {"valid": False, "problems": [f"receipt is not JSON: {e}"], "exit_code": exitcodes.RECEIPT_INVALID}
    keys = dict(config.get("trusted_keys") or {})
    extra = args.get("public_keys") or {}
    if not isinstance(extra, dict):
        raise ActionError("bad_request", "`public_keys` maps a key id to a base64 public key")
    keys.update(extra)
    if args.get("public_key") is not None:
        raw = signer_mod.unb64(args["public_key"], 32)
        if raw is None:
            raise ActionError("bad_request", "`public_key` must be base64 of 32 raw bytes")
        keys[signer_mod.key_id(raw)] = args["public_key"]
    expect_diff = args.get("expect_diff_sha256")
    diff = _diff(args)
    if diff is not None:
        expect_diff = sha256_hex(diff)
    trust_embedded = bool(args.get("trust_embedded_key", False))
    problems = receipt_mod.verify(receipt, keys, expect_head_sha=args.get("expect_head_sha"), expect_diff_sha256=expect_diff, trust_embedded_key=trust_embedded)
    body = receipt.get("body") if isinstance(receipt, dict) and isinstance(receipt.get("body"), dict) else {}
    key = body.get("key_id")
    return {
        "valid": not problems,
        "problems": problems,
        "exit_code": exitcodes.RECEIPT_INVALID if problems else 0,
        # `trusted` is false when the only key the signature was checked against is the one the receipt carries.
        "trusted": not problems and isinstance(key, str) and key in keys,
        "verdict": body.get("verdict") if not problems else None,
        "head_sha": (body.get("subject") or {}).get("head_sha") if isinstance(body.get("subject"), dict) else None,
        "diff_sha256": body.get("diff_sha256"),
        "key_id": key,
        "digest": receipt.get("digest") if isinstance(receipt, dict) else None,
    }
