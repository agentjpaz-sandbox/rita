"""`receipt/v1`: the signed record of one review verdict.

    {
      "body": { ...see build_body... },
      "digest": "<sha256 hex of canonical(body)>",
      "signature": {"alg": "ed25519", "key_id": "ed25519:<16 hex>",
                    "public_key": "<base64, 32 raw bytes>", "value": "<base64, 64 raw bytes>"}
    }

The signature is plain Ed25519 (RFC 8032, no prehash, no context) over `canonical(body)`: the
value of `body` alone, printed as canonical.py describes (sorted keys, no whitespace, UTF-8,
integers only). `digest` and `signature` are outside the signed bytes. `body.key_id` is inside
them, so a signature cannot be re-attributed to another key.

A verifier must take the public key from its own trust store, looked up by `key_id`. The
`public_key` carried in the receipt is a convenience for display and for finding the right key; a
receipt that verifies only against the key it carries proves nothing about who signed it.

`verify` returns a list of problems and never raises: an empty list means valid.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Mapping

from . import signer as signer_mod
from .canonical import CanonicalError, canonical, sha256_hex

SCHEMA = "receipt/v1"
KIND_VERDICT = "review.verdict"
VERDICTS = ("clean", "blocking")
OUTCOMES = ("confirmed", "unverified", "advisory", "refuted", "duplicate")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{7,64}$")
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class ReceiptError(Exception):
    """A receipt could not be built or sealed."""


def now_utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def finding_hash(finding: Mapping[str, Any]) -> str:
    """sha256("<file>[:<line>]\\n<claim>"): stable across runs, so a later review can name the same defect."""
    line = finding.get("line")
    where = str(finding.get("file", "")) + (f":{line}" if isinstance(line, int) and line > 0 else "")
    return sha256_hex(where + "\n" + str(finding.get("claim", "")))


def build_body(
    *,
    head_sha: str,
    diff_sha256: str,
    lenses: list[str],
    verdict: str,
    counts: Mapping[str, int],
    items: list[dict],
    key_id: str,
    issued_at: str,
    base_sha: str = "",
    repo: str = "",
    pr: int | None = None,
    tier: str = "",
    engine: str = "",
    models: Mapping[str, str] | None = None,
    isolated: bool = True,
    inputs: Mapping[str, str] | None = None,
    parent: str | None = None,
) -> dict:
    """The body to seal. Integers and strings only; costs and timings stay out of the sealed part."""
    if verdict not in VERDICTS:
        # Deliberate: there is no receipt for "did not run". An incomplete review signs nothing.
        raise ReceiptError(f"verdict must be one of {VERDICTS}, not {verdict!r}")
    subject: dict[str, Any] = {"head_sha": head_sha, "base_sha": base_sha, "repo": repo}
    if pr is not None:
        subject["pr"] = pr
    return {
        "schema": SCHEMA,
        "kind": KIND_VERDICT,
        "subject": subject,
        "diff_sha256": diff_sha256,
        "lenses": sorted(lenses),
        "tier": tier,
        "verdict": verdict,
        "findings": {"counts": {k: int(v) for k, v in counts.items()}, "items": items},
        "reviewer": {"engine": engine, "isolated": bool(isolated), "models": dict(models or {})},
        "inputs": dict(inputs or {}),
        "parent": parent,
        "key_id": key_id,
        "issued_at": issued_at,
    }


def seal(body: dict, signer: signer_mod.Signer) -> dict:
    """Sign a body. Refuses a body whose key_id is not the signer's."""
    public = signer.public_key()
    if body.get("key_id") != signer_mod.key_id(public):
        raise ReceiptError("body.key_id does not name the signing key")
    try:
        message = canonical(body)
    except CanonicalError as e:
        raise ReceiptError(f"receipt body is not canonical: {e}") from e
    value = signer.sign(message)
    receipt = {
        "body": body,
        "digest": sha256_hex(message),
        "signature": {"alg": "ed25519", "key_id": body["key_id"], "public_key": signer_mod.b64(public), "value": signer_mod.b64(value)},
    }
    problems = verify(receipt, {body["key_id"]: signer_mod.b64(public)})
    if problems:  # never hand out a receipt this module would itself reject
        raise ReceiptError("sealed receipt does not verify: " + "; ".join(problems))
    return receipt


def _shape_problems(body: Any) -> list[str]:
    if not isinstance(body, dict):
        return ["body is not an object"]
    out = []
    if body.get("schema") != SCHEMA:
        out.append(f"body.schema is not {SCHEMA!r}")
    if body.get("kind") != KIND_VERDICT:
        out.append(f"body.kind is not {KIND_VERDICT!r}")
    if body.get("verdict") not in VERDICTS:
        out.append(f"body.verdict is not one of {list(VERDICTS)}")
    subject = body.get("subject")
    if not isinstance(subject, dict) or not isinstance(subject.get("head_sha"), str) or not _COMMIT.match(subject.get("head_sha", "")):
        out.append("body.subject.head_sha is not a commit id")
    if not isinstance(body.get("diff_sha256"), str) or not _SHA.match(body.get("diff_sha256", "")):
        out.append("body.diff_sha256 is not a sha256 hex digest")
    lenses = body.get("lenses")
    if not isinstance(lenses, list) or not lenses or not all(isinstance(x, str) and x for x in lenses):
        out.append("body.lenses is not a non-empty list of lens ids")
    findings = body.get("findings")
    counts = findings.get("counts") if isinstance(findings, dict) else None
    if not isinstance(counts, dict) or type(counts.get("blocking")) is not int or not isinstance(findings.get("items"), list):
        out.append("body.findings has no counts.blocking or no items")
    elif (counts["blocking"] > 0) != (body.get("verdict") == "blocking"):
        out.append("body.verdict disagrees with body.findings.counts.blocking")
    if not isinstance(body.get("issued_at"), str) or not _TIME.match(body.get("issued_at", "")):
        out.append("body.issued_at is not YYYY-MM-DDTHH:MM:SSZ")
    if not isinstance(body.get("key_id"), str) or not body.get("key_id"):
        out.append("body.key_id is missing")
    return out


def verify(
    receipt: Any,
    trusted_keys: Mapping[str, str] | None = None,
    *,
    expect_head_sha: str | None = None,
    expect_diff_sha256: str | None = None,
    trust_embedded_key: bool = False,
    verify_fn: Callable[[bytes, bytes, bytes], bool] | None = None,
) -> list[str]:
    """Every reason this receipt must not be relied on; [] when there is none.

    `trusted_keys` maps key id to a base64 raw public key. `trust_embedded_key` checks the
    signature against the key the receipt carries: integrity only, no statement about the signer.
    """
    try:
        return _verify(receipt, trusted_keys or {}, expect_head_sha, expect_diff_sha256, trust_embedded_key, verify_fn or signer_mod.verify)
    except Exception as e:  # a verifier that can be crashed can be bypassed by whoever catches the crash
        return [f"receipt could not be checked: {type(e).__name__}: {e}"]


def _verify(receipt, trusted_keys, expect_head_sha, expect_diff_sha256, trust_embedded_key, verify_fn) -> list[str]:
    if not isinstance(receipt, dict):
        return ["receipt is not an object"]
    unknown = sorted(set(receipt) - {"body", "digest", "signature"})
    if unknown:
        return [f"receipt has unknown top-level field(s): {', '.join(map(str, unknown))}"]
    body, sig = receipt.get("body"), receipt.get("signature")
    problems = _shape_problems(body)
    if not isinstance(body, dict):
        return problems
    try:
        message = canonical(body)
    except CanonicalError as e:
        return problems + [f"body is not canonical: {e}"]
    if receipt.get("digest") != sha256_hex(message):
        problems.append("digest does not match the body")
    if not isinstance(sig, dict):
        return problems + ["signature is missing"]
    if sig.get("alg") != "ed25519":
        problems.append("signature.alg is not ed25519")
    key_id = body.get("key_id")
    if sig.get("key_id") != key_id:
        problems.append("signature.key_id differs from body.key_id")
    value = signer_mod.unb64(sig.get("value"), 64)
    if value is None:
        problems.append("signature.value is not base64 of 64 bytes")
    embedded = signer_mod.unb64(sig.get("public_key"), 32)
    if isinstance(key_id, str) and key_id in trusted_keys:
        public = signer_mod.unb64(trusted_keys[key_id], 32)
        if public is None:
            problems.append(f"trusted key {key_id} is not base64 of 32 bytes")
    elif trust_embedded_key:
        public = embedded
        if public is None:
            problems.append("signature.public_key is not base64 of 32 bytes")
    else:
        public = None
        problems.append(f"no trusted key for key id {key_id!r}")
    if public is not None:
        if signer_mod.key_id(public) != key_id:
            problems.append("key id does not match the public key")
        elif value is not None and not verify_fn(public, message, value):
            problems.append("signature does not verify")
    if expect_head_sha is not None and (body.get("subject") or {}).get("head_sha") != expect_head_sha:
        problems.append("the receipt is for another head commit")
    if expect_diff_sha256 is not None and body.get("diff_sha256") != expect_diff_sha256:
        problems.append("the receipt is for another diff")
    return problems
