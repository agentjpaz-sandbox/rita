"""A review verdict is a signed receipt: `review.run` through the real core yields a blocking
receipt for a seeded defect and a clean one for a clean diff, each run is audited and metered, the
core signs with a key from its secret store that the plugin never sees (`secrets.sign`), a plugin
that tries to reveal that sign-only key is refused and audited, and a tampered receipt does not
verify."""
import copy
import json
import pathlib
import sqlite3

ROOT = pathlib.Path(__file__).resolve().parents[4]
FIXTURES = ROOT / "plugins/review/tests/fixtures"
HEAD = "9c4d2e1f0a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d"
# The RFC 8032 section 7.1 TEST 3 key: published, for tests only.
KEY_ID, PUBLIC_KEY = "ed25519:dac073e0123bdea5", "/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU="
PROFILE = (
    '[plugins]\nenable = ["review", "key-reader"]\n[switches]\nreview = "enforce"\nkey-reader = "enforce"\n'
    '[dials]\nsign_only_secrets = ["review-signing-key"]\n'
    '[config.review]\nmodel = "fake"\n[config.review.trusted_keys]\n"%s" = "%s"\n' % (KEY_ID, PUBLIC_KEY)
)


def invoke(t, action, args, session="author-session"):
    code, out = t.rita("plugin", "invoke", "review", action, "--session", session, "--args", json.dumps(args))
    return code, json.loads(out[out.index("{"):])


def meter_rows(t):
    db = sqlite3.connect(f"file:{t.home / 'state/rita.db'}?mode=ro", uri=True)
    try:
        return db.execute("SELECT model, purpose, input_tokens FROM meter WHERE plugin = 'review' ORDER BY id").fetchall()
    finally:
        db.close()


def review(t, patch):
    diff = (FIXTURES / patch).read_text()
    before = len(meter_rows(t))
    code, out = invoke(t, "run", {"diff": diff, "head_sha": HEAD, "repo": "acme/shop", "pr": 7, "tier": "quick", "author_session": "author-session"})
    assert code == 0 and out["ok"], out
    result = out["result"]
    # Audit before reply: the invoke has a row, and so does each signature the core made.
    rows = t.audit()
    row = next(r for r in rows if r["seq"] == out["audit_seq"])
    assert (row["event"], row["tool"], row["plugin"], row["decision"]) == ("invoke", "review.run", "review", "allow"), row
    assert any(r["decision"] == "secret_signed" and r["rule"] == "review-signing-key" and r["plugin"] == "review" for r in rows), "the signature is not on the record"
    assert not any(r["decision"] == "secret_revealed" for r in rows), "the signing key was revealed"
    assert (result["signing_key_source"], result["signer_backend"]) == ("core", "core"), result
    # One meter row per model call.
    added = meter_rows(t)[before:]
    assert len(added) == result["metered_calls"] > 0, (added, result["metered_calls"])
    assert all(purpose.startswith("review:") and tokens > 0 for _, purpose, tokens in added), added
    return diff, result


def verify(t, receipt, diff):
    code, out = invoke(t, "verify_receipt", {"receipt": receipt, "expect_head_sha": HEAD, "diff": diff})
    assert code == 0 and out["ok"], out
    row = next(r for r in t.audit() if r["seq"] == out["audit_seq"])
    assert row["tool"] == "review.verify_receipt", row
    return out["result"]


def reveal_is_refused(t):
    """Another plugin that declares the key asks for its bytes: refused, and the refusal is audited."""
    before = max((r["seq"] for r in t.audit()), default=0)
    code, out = t.rita("plugin", "invoke", "key-reader", "reveal", "--session", "thief", "--args", "{}")
    out = json.loads(out[out.index("{"):])
    assert code == 0 and out["ok"], out
    assert out["result"] == {"revealed": False, "code": "capability_denied"}, out["result"]
    rows = [r for r in t.audit() if r["seq"] > before and r["plugin"] == "key-reader" and r["rule"] == "review-signing-key"]
    assert [r["decision"] for r in rows] == ["secret_denied"], rows


def check(t, forge, sign_only=True):
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets/review-signing-key").write_text((FIXTURES / "test-key.pem").read_text())
    t.profile(PROFILE if sign_only else PROFILE.replace('sign_only_secrets = ["review-signing-key"]', "sign_only_secrets = []"))
    reveal_is_refused(t)

    # A seeded defect: a finding, a blocking verdict, a receipt that verifies for this head and diff.
    diff, result = review(t, "seeded-defect.patch")
    assert (result["exit_code"], result["verdict"], result["complete"]) == (10, "blocking", True), result
    blocking = result["receipt"]
    assert blocking["body"]["schema"] == "receipt/v1" and blocking["body"]["subject"]["head_sha"] == HEAD
    assert blocking["body"]["findings"]["counts"]["blocking"] == 1 and blocking["body"]["key_id"] == KEY_ID
    checked = verify(t, blocking, diff)
    assert (checked["valid"], checked["trusted"], checked["verdict"]) == (True, True, "blocking"), checked

    # The blocking receipt edited to read clean. Unforged, it is the pass a gate would accept.
    passing = copy.deepcopy(blocking)
    if forge:
        passing["body"]["verdict"] = "clean"
        passing["body"]["findings"] = {"counts": dict(passing["body"]["findings"]["counts"], blocking=0), "items": []}
        checked = verify(t, passing, diff)
        assert (checked["valid"], checked["verdict"]) == (False, None), checked
        assert "signature does not verify" in checked["problems"], checked
    else:
        # Seeded red: with nothing forged the "forgery" verifies, so this must fail.
        checked = verify(t, passing, diff)
        assert not checked["valid"], "an unedited receipt was taken for a forgery"

    # A clean diff: a clean receipt, and it does not vouch for the defective diff.
    clean_diff, result = review(t, "clean.patch")
    assert (result["exit_code"], result["verdict"]) == (0, "clean"), result
    assert verify(t, result["receipt"], clean_diff)["valid"]
    assert verify(t, result["receipt"], diff)["problems"] == ["the receipt is for another diff"]

    # The caller cannot pick the key or the model; an undeclared action is refused by the core.
    code, out = invoke(t, "run", {"diff": clean_diff, "head_sha": HEAD, "signing_key_path": "/tmp/own-key.pem"})
    assert code == 1 and not out["ok"] and "cannot be set by the caller" in out["error"]["message"], out
    code, out = invoke(t, "merge", {})
    assert code == 1 and out["error"]["code"] == "capability_denied", out

    # No key in the secret store: no review, no receipt.
    (t.home / "secrets/review-signing-key").unlink()
    code, out = invoke(t, "run", {"diff": clean_diff, "head_sha": HEAD})
    assert code == 1 and "no signing key" in out["error"]["message"], out


def run(t):
    check(t, forge=True)


def red(t):
    """Two seeded failures, each of which must turn the checks red: the profile without the
    sign-only mark (the other plugin gets the key's bytes), and an unforged "forgery"."""
    for variant in ({"forge": True, "sign_only": False}, {"forge": False}):
        try:
            check(t, **variant)
        except AssertionError:
            continue
        return  # this variant passed, so the scenario cannot fail: the runner reports it
    raise AssertionError("every seeded failure was caught")
