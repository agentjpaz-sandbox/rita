"""The merge gate judges a signed review receipt and publishes the verdict as a commit status on the
forge. A receipt for another head, a changed receipt and a fake-engine receipt are refused, nothing
is published for them, and every evaluation is on the audit record. Then the whole chain: the
review plugin signs receipts through the core and the gate judges those."""
import json

from fakeforge import FakeForge
from harness import ROOT

REPO, HEAD = "acme/app", "a" * 40
FIXTURES = ROOT / "plugins/gate/scenarios/fixtures"
DIFF = "diff --git a/src/pay.py b/src/pay.py\n+amount = clamp(amount)\n"
# The public half of the fixed test key the fixtures are signed with (plugins/gate/rust/examples/fixtures.rs).
TRUSTED = json.load(open(ROOT / "plugins/gate/scenarios/pass.json"))["config"]["trusted_keys"]


def receipt(name):
    return json.load(open(FIXTURES / name / "receipt.json"))


def newest(forge, repo=REPO, head=HEAD):
    """The status that stands on the head commit: the last one posted for the gate's context."""
    return [s for s in forge.statuses(repo, head) if s["context"] == "rita/review"][-1]


def evaluate(t, *receipts, repo=REPO, pr=1):
    code, out = t.rita("plugin", "invoke", "gate", "evaluate", "--args", json.dumps({"repo": repo, "pr": pr, "receipts": list(receipts)}))
    reply = json.loads(out)
    assert code == 0 and reply["ok"], out
    row = next(r for r in t.audit() if r["seq"] == reply["audit_seq"])
    assert (row["event"], row["tool"]) == ("invoke", "gate.evaluate"), row
    return reply["result"]


def check(t, trusted, allow_fake=False):
    forge = FakeForge(t.dir / "forge.json")
    assert forge.seed_pr(REPO, "feature", HEAD, diff=DIFF, files=["src/pay.py"]) == 1
    t.profile('[plugins]\nenable = ["gate"]\n[switches]\ngate = "enforce"\n[config.gate]\n' + forge.config()
              + f"trusted_keys = {json.dumps(trusted)}\n" + ("allow_fake_engine = true\n" if allow_fake else ""))
    before = len(t.audit())

    # Refused: each of these leaves the head with no verdict (exit 8) and publishes nothing.
    tampered = receipt("blocking")
    tampered["body"]["verdict"] = "clean"
    for name, bad, why in (("stale head", receipt("stale-head"), "bbbbbbbb"),
                           ("tampered", tampered, "the body was changed"),
                           ("fake engine", receipt("fake-engine"), "fake")):
        out = evaluate(t, bad)
        assert (out["decision"], out["exit"], out["step"]) == ("deny", 8, "review"), (name, out)
        assert why in " ".join(out["reasons"] + out["evidence"]["rejected_receipts"]), (name, out)
        assert out["evidence"]["status_published"] is None, (name, out)
    assert forge.statuses(REPO, HEAD) == [], "a refused receipt must not publish a status"
    assert not [c for c in forge.log() if c["op"] == "set_status"]

    # A clean verdict from a review below the profile's minimum tier (default: full) is not a pass.
    out = evaluate(t, receipt("quick-tier"))
    assert (out["exit"], out["evidence"]["status_published"]) == (8, None), out
    assert 'below the minimum "full"' in out["evidence"]["rejected_receipts"][0], out
    assert forge.statuses(REPO, HEAD) == []

    # A blocking verdict for this head denies, and the failure is published on the head commit.
    out = evaluate(t, receipt("blocking"))
    assert (out["decision"], out["exit"]) == ("deny", 6), out
    status = newest(forge)
    assert (status["context"], status["state"]) == ("rita/review", "failure"), status

    # A clean verdict for this head allows, and success replaces the failure.
    out = evaluate(t, receipt("clean"))
    assert (out["decision"], out["exit"], out["evidence"]["verdict"]) == ("allow", 0, "clean"), out
    status = newest(forge)
    assert (status["context"], status["state"]) == ("rita/review", "success"), status
    assert "no blocking findings" in status["description"], status

    # Six evaluations, six audit rows; the gate never merged.
    rows = [r for r in t.audit()[before:] if r["tool"] == "gate.evaluate"]
    assert len(rows) == 6, rows
    assert not [c for c in forge.log() if c["op"] == "merge"]
    # Merging is a separate action behind an operator grant: an agent's call only asks.
    code, out = t.rita("plugin", "invoke", "gate", "merge", "--args", json.dumps({"repo": REPO, "pr": 1}))
    assert code == 3 and json.loads(out)["decision"] == "ask", out


# The review plugin's own fixtures: two patches and a published test key (RFC 8032 section 7.1 TEST 3).
REVIEW = ROOT / "plugins/review/tests/fixtures"
REVIEW_KEY = "/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU="
SHOP, SHOP_HEAD, SHOP_HEAD2 = "acme/shop", "9c4d2e1f0a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d", "b" * 40


def chain(t):
    """review.run signs the receipt; gate.evaluate judges it. The review plugin's only model in a
    test is its fake one, so the gate refuses its receipts until the test-only setting is on."""
    forge = FakeForge(t.dir / "shop.json")
    defect, clean = (REVIEW / "seeded-defect.patch").read_text(), (REVIEW / "clean.patch").read_text()
    assert forge.seed_pr(SHOP, "feature", SHOP_HEAD, diff=defect, files=["shop/cart.py"]) == 1
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets/review-signing-key").write_text((REVIEW / "test-key.pem").read_text())

    def profile(allow_fake):
        t.profile('[plugins]\nenable = ["gate", "review"]\n[switches]\ngate = "enforce"\nreview = "enforce"\n'
                  '[config.review]\nmodel = "fake"\n[config.gate]\n' + forge.config()
                  + f"trusted_keys = {json.dumps([REVIEW_KEY])}\n" + ("allow_fake_engine = true\n" if allow_fake else ""))

    def review(diff, head, tier="full"):
        code, out = t.rita("plugin", "invoke", "review", "run", "--session", "author-session", "--args",
                           json.dumps({"diff": diff, "head_sha": head, "repo": SHOP, "pr": 1, "tier": tier, "author_session": "author-session"}))
        reply = json.loads(out[out.index("{"):])
        assert code == 0 and reply["ok"], out
        return reply["result"]["receipt"]

    profile(allow_fake=False)
    blocking = review(defect, SHOP_HEAD)
    assert blocking["body"]["verdict"] == "blocking" and blocking["body"]["reviewer"]["engine"] == "fake", blocking["body"]
    out = evaluate(t, blocking, repo=SHOP)
    assert (out["exit"], out["evidence"]["status_published"]) == (8, None), out
    assert forge.statuses(SHOP, SHOP_HEAD) == []

    profile(allow_fake=True)
    out = evaluate(t, blocking, repo=SHOP)
    assert (out["decision"], out["exit"]) == ("deny", 6), out
    assert newest(forge, SHOP, SHOP_HEAD)["state"] == "failure"

    # The author pushes a fix. The old verdict says nothing about the new head; a review of it does.
    forge.call("push", repo=SHOP, branch="feature", sha=SHOP_HEAD2, diff=clean, files=["shop/cart.py"])
    out = evaluate(t, blocking, repo=SHOP)
    assert out["exit"] == 8, out
    # A quick review of the fix is below the minimum tier; a full one is the pass.
    out = evaluate(t, blocking, review(clean, SHOP_HEAD2, tier="quick"), repo=SHOP)
    assert out["exit"] == 8 and "below the minimum" in " ".join(out["evidence"]["rejected_receipts"]), out
    out = evaluate(t, blocking, review(clean, SHOP_HEAD2), repo=SHOP)
    assert (out["decision"], out["exit"], out["evidence"]["head"]) == ("allow", 0, SHOP_HEAD2), out
    assert newest(forge, SHOP, SHOP_HEAD2)["state"] == "success"
    assert newest(forge, SHOP, SHOP_HEAD)["state"] == "failure", "the old head keeps its own verdict"


def run(t):
    check(t, TRUSTED)
    chain(t)


def red(t):
    # The test-only setting that accepts the fake review engine: the fake-engine receipt now passes
    # where the scenario says it must be refused.
    check(t, TRUSTED, allow_fake=True)
