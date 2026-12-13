"""The gate with a reviewer wired in: with no reusable verdict for the head, `gate.evaluate` runs
`review.run` through the daemon on the pull request's diff (its own audit row; the core signs),
judges the receipt against the gate's trust store and publishes the verdict. The review plugin
files every receipt it signs in the operator's receipt directory, which the gate reads, so a second
evaluation of the same head reuses the verdict instead of reviewing again. `check` only reads: it
never starts a review."""
import json

from fakeforge import FakeForge
from harness import ROOT

REVIEW = ROOT / "plugins/review/tests/fixtures"
# The public half of the review plugin's test key (RFC 8032 section 7.1 TEST 3).
REVIEW_KEY = "/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU="
SHOP, HEAD, HEAD2 = "acme/shop", "9c4d2e1f0a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d", "b" * 40


def newest(forge, head):
    return [s for s in forge.statuses(SHOP, head) if s["context"] == "rita/review"][-1]


def gate(t, action):
    code, out = t.rita("plugin", "invoke", "gate", action, "--session", "author-session", "--args", json.dumps({"repo": SHOP, "pr": 1}))
    reply = json.loads(out[out.index("{"):])
    assert code == 0 and reply["ok"], out
    return reply["result"]


def reviews(t):
    return [r for r in t.audit() if r["event"] == "invoke" and r["tool"] == "review.run"]


def check(t, wired):
    forge = FakeForge(t.dir / "shop.json")
    defect, clean = (REVIEW / "seeded-defect.patch").read_text(), (REVIEW / "clean.patch").read_text()
    assert forge.seed_pr(SHOP, "feature", HEAD, diff=defect, files=["src/pay.py"]) == 1
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets/review-signing-key").write_text((REVIEW / "test-key.pem").read_text())
    receipts = t.dir / "receipts"
    t.profile('[plugins]\nenable = ["gate", "review"]\n[switches]\ngate = "enforce"\nreview = "enforce"\n'
              '[dials]\nsign_only_secrets = ["review-signing-key"]\n'
              f'[config.review]\nmodel = "fake"\nreceipts_dir = {json.dumps(str(receipts))}\n'
              '[config.gate]\n' + forge.config() + f"trusted_keys = {json.dumps([REVIEW_KEY])}\nallow_fake_engine = true\n"
              f"receipts_dir = {json.dumps(str(receipts))}\n" + ('reviewer = "review"\n' if wired else ""))
    receipts.mkdir(exist_ok=True)

    # check only reads: no verdict, no review started.
    out = gate(t, "check")
    assert (out["exit"], reviews(t)) == (8, []), out

    # evaluate reviews the head: a blocking verdict, published as a failure, one audited review run.
    out = gate(t, "evaluate")
    assert (out["decision"], out["exit"], out["evidence"]["verdict"]) == ("deny", 6, "blocking"), out
    assert newest(forge, HEAD)["state"] == "failure"
    ran = reviews(t)
    assert len(ran) == 1 and ran[0]["plugin"] == "review" and ran[0]["decision"] == "allow", ran
    rows = t.audit()
    assert any(r["decision"] == "secret_signed" and r["rule"] == "review-signing-key" for r in rows), "the core did not sign"
    filed = sorted(p.name for p in receipts.iterdir())
    assert filed == [out["evidence"]["receipt"] + ".json"], (filed, out["evidence"])

    # Again: the filed verdict names this head and diff, so it is reused; no second review.
    again = gate(t, "evaluate")
    assert (again["exit"], again["evidence"]["receipt"]) == (6, out["evidence"]["receipt"]), again
    assert len(reviews(t)) == 1, "the verdict was not reused"

    # The author pushes a fix: the old verdict says nothing about the new head; a fresh review passes it.
    forge.call("push", repo=SHOP, branch="feature", sha=HEAD2, diff=clean, files=["src/pay.py"])
    out = gate(t, "evaluate")
    assert (out["decision"], out["exit"], out["evidence"]["head"]) == ("allow", 0, HEAD2), out
    assert newest(forge, HEAD2)["state"] == "success"
    assert newest(forge, HEAD)["state"] == "failure", "the old head keeps its own verdict"
    assert len(reviews(t)) == 2
    assert not [c for c in forge.log() if c["op"] == "merge"], "evaluate never merges"


def run(t):
    check(t, wired=True)


def red(t):
    # No reviewer wired: the gate only consumes receipts, so the head has no verdict (exit 8).
    check(t, wired=False)
