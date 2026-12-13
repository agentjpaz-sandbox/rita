"""The loop's REVIEW stage runs the real review plugin through the core and verifies its receipt:
`loop.step` at REVIEW invokes `review.run` (its own audit row; the core signs), the loop checks the
signature against the operator's `review_trusted_keys`, that the receipt names the reviewed tree
and diff, and only then ships. A blocking verdict sends the run back with the findings. The review
plugin's only model in a test is its fake one, which the loop refuses unless the test-only
`review_allow_fake_engine` is on."""
import json
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[4]
FIXTURES = ROOT / "tests/e2e/fixtures/loop"
REVIEW = ROOT / "plugins/review/tests/fixtures"
# The public half of the review plugin's test key (RFC 8032 section 7.1 TEST 3).
REVIEW_KEY = "/FHNjmIYoaONpH7QAjDwWAgW7RO6MwOsXeuRFUiQgCU="
TO_REVIEW = ["UNDERSTAND", "SPEC", "TEST-FIRST", "IMPLEMENT", "SELF-VERIFY", "IMPLEMENT", "SELF-VERIFY"]


def repo(t, name):
    r = t.workspace / name
    (r / "src").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "src/client.txt").write_text("name=client\nretry_limit=3\n")
    (r / "tests/test_base.sh").write_text("grep -q '^name=client$' src/client.txt\n")
    (r / "ci.sh").write_text('set -e\nfor t in tests/*.sh; do sh "$t" || { echo "FAIL $t"; exit 1; }; done\necho ok\n')
    for argv in (["git", "init", "-q", "-b", "main", "."], ["git", "add", "-A"],
                 ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "init"]):
        subprocess.run(argv, cwd=r, check=True, capture_output=True)
    return r


def profile(t, allow_fake):
    command = lambda name, *rest: json.dumps(["python3", str(FIXTURES / name), *rest])  # noqa: E731
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets/review-signing-key").write_text((REVIEW / "test-key.pem").read_text())
    t.profile(f'''
[plugins]
enable = ["loop", "review"]
[switches]
loop = "enforce"
review = "enforce"
[dials]
sign_only_secrets = ["review-signing-key"]
[config.review]
model = "fake"
[config.loop]
worker_command = {command("worker.py", "wrong-first")}
forge_command = {command("forge.py")}
verify_command = ["sh", "ci.sh"]
review_plugin = "review"
review_trusted_keys = {json.dumps([REVIEW_KEY])}
review_tier = "quick"
{"review_allow_fake_engine = true" if allow_fake else ""}
[config.loop.aliases]
plan = "fake-plan"
test = "fake-test"
write = "fake-write"
review-1 = "fake-review-1"
review-2 = "fake-review-2"
''')


def ok(t, action, **args):
    code, out = t.rita("plugin", "invoke", "loop", action, "--args", json.dumps(args))
    reply = json.loads(out[out.index("{"):])
    assert code == 0 and reply["ok"] is True, reply
    return reply["result"]


def to_review(t, r, subject):
    run = ok(t, "start", kind="dev-loop", subject=subject, task="Add a clamp setting\n\nsrc/client.txt must carry clamp=ok.", repo=str(r))["row"]["run"]
    for expected in TO_REVIEW:
        row = ok(t, "step", run=run)["row"]
        assert row["stage"] == expected, f"expected {expected}, the machine ran {row['stage']}: {row.get('reason')}"
    assert ok(t, "status", run=run)["row"]["next_stage"] == "REVIEW"
    return run


def reviews(t):
    return [a for a in t.audit() if a["event"] == "invoke" and a["tool"] == "review.run"]


def check(t, allow_fake):
    profile(t, allow_fake)

    # A clean tree: the review plugin is invoked through the core, its receipt verifies, the run ships.
    r = repo(t, "clean")
    run = to_review(t, r, "T-clean")
    before = len(reviews(t))
    row = ok(t, "step", run=run)["row"]
    assert (row["stage"], row["result"], row["next_stage"]) == ("REVIEW", "pass", "SHIP"), row
    assert row["evidence"] == {"kind": "review", "value": "clean"}, row
    assert len(row["review_receipt"]) == 64, row
    ran = reviews(t)[before:]
    assert len(ran) == 1 and ran[0]["plugin"] == "review" and ran[0]["decision"] == "allow", ran
    rows = t.audit()
    assert any(a["decision"] == "secret_signed" and a["rule"] == "review-signing-key" for a in rows), "the core did not sign"
    assert not any(a["decision"] == "secret_revealed" for a in rows), "the signing key was revealed"
    shipped = ok(t, "step", run=run)["row"]
    assert (shipped["stage"], shipped["next_stage"], shipped["pr"]) == ("SHIP", "DONE", 7), shipped
    assert shipped["review_receipt"] == row["review_receipt"], "SHIP names the verified receipt"
    commit = subprocess.run(["git", "log", "-1", "--format=%B", shipped["head_sha"]], cwd=r, capture_output=True, text=True).stdout
    assert f"Review-Receipt: {row['review_receipt']}" in commit, commit

    # A tree with a defect the fake engine flags: blocking, back to IMPLEMENT with the finding.
    r = repo(t, "defect")
    run = to_review(t, r, "T-defect")
    ws = t.home / "state/plugins/loop/workspaces" / run
    (ws / "src/pay.py").write_text('discount = eval(request.args.get("discount", "0"))\n')
    row = ok(t, "step", run=run)["row"]
    assert (row["stage"], row["result"], row["next_stage"]) == ("REVIEW", "back-edge", "IMPLEMENT"), row
    assert row["evidence"] == {"kind": "review", "value": "blocking"} and "src/pay.py:1" in row["reason"], row


def run(t):
    check(t, allow_fake=True)


def red(t):
    # The test-only setting off: a fake-engine receipt is not a review, so REVIEW never passes.
    check(t, allow_fake=False)
