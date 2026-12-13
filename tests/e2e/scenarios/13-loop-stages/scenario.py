"""The loop plugin through the real binary and daemon: `invoke loop.step` runs one stage, the
machine re-runs the check itself, a claimed success with a failing check does not advance, and the
ledger survives a killed daemon. The model, the reviewer and the forge are fakes; the check is a
real process with a real exit code."""
import json
import pathlib
import subprocess

FIXTURES = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "loop"
STAGES = ["UNDERSTAND", "SPEC", "TEST-FIRST", "IMPLEMENT", "SELF-VERIFY", "IMPLEMENT", "SELF-VERIFY", "REVIEW", "SHIP"]


def repo(t):
    r = t.workspace / "repo"
    if r.exists():
        return r
    (r / "src").mkdir(parents=True)
    (r / "tests").mkdir()
    (r / "src/client.txt").write_text("name=client\nretry_limit=3\n")
    (r / "tests/test_base.sh").write_text("grep -q '^name=client$' src/client.txt\n")
    (r / "ci.sh").write_text('set -e\nfor t in tests/*.sh; do sh "$t" || { echo "FAIL $t"; exit 1; }; done\necho ok\n')
    for argv in (["git", "init", "-q", "-b", "main", "."], ["git", "add", "-A"],
                 ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "init"]):
        subprocess.run(argv, cwd=r, check=True, capture_output=True)
    return r


def profile(t, worker_mode):
    command = lambda name, *rest: json.dumps(["python3", str(FIXTURES / name), *rest])
    t.profile(f'''
[plugins]
enable = ["loop"]
[switches]
loop = "enforce"
[config.loop]
worker_command = {command("worker.py", worker_mode)}
review_command = {command("reviewer.py")}
forge_command = {command("forge.py")}
verify_command = ["sh", "ci.sh"]
[config.loop.aliases]
plan = "fake-plan"
test = "fake-test"
write = "fake-write"
review-1 = "fake-review-1"
review-2 = "fake-review-2"
''')


def invoke(t, action, **args):
    code, out = t.rita("plugin", "invoke", "loop", action, "--args", json.dumps(args))
    return code, json.loads(out[out.index("{"):])


def ok(t, action, **args):
    code, reply = invoke(t, action, **args)
    assert code == 0 and reply["ok"] is True, reply
    return reply["result"]


def check(t, worker_mode):
    r = repo(t)
    profile(t, worker_mode)

    # Investigate: one read-only stage. The answer is an artifact; the checkout is not touched.
    run = ok(t, "start", kind="investigate", subject=f"Q-{worker_mode}", task="Where is the retry limit set?", repo=str(r))["row"]["run"]
    row = ok(t, "step", run=run)["row"]
    assert (row["stage"], row["result"], row["next_stage"]) == ("INVESTIGATE", "pass", "DONE"), row
    assert ok(t, "status", run=run)["row"]["outcome"] == "done"
    code, reply = invoke(t, "step", run=run)
    assert code == 1 and "ended" in reply["error"]["message"], reply
    assert subprocess.run(["git", "status", "--porcelain"], cwd=r, capture_output=True, text=True).stdout == ""

    # Code: one stage per invoke. A caller cannot bring its own verify command.
    code, reply = invoke(t, "start", kind="dev-loop", subject="T-1", task="Add clamp", repo=str(r), verify_command=["true"])
    assert code == 1 and "does not take" in reply["error"]["message"], reply
    run = ok(t, "start", kind="dev-loop", subject=f"T-{worker_mode}", task="Add a clamp setting\n\nsrc/client.txt must carry clamp=ok.", repo=str(r))["row"]["run"]
    rows = []
    for expected in STAGES:
        row = ok(t, "step", run=run)["row"]
        rows.append(row)
        assert row["stage"] == expected, f"expected {expected}, the machine ran {row['stage']}: {row.get('reason')}"
        if len(rows) == 5:
            # The first SELF-VERIFY: the model said the check passes; the machine ran it and it failed.
            assert (row["result"], row["next_stage"]) == ("back-edge", "IMPLEMENT"), row
            assert row["ground_truth"]["state"] == "failed" and row["ground_truth"]["exit_code"] == 1, row
            assert row["claim_unverified"] is True, row
            # The ledger is on disk, not in the daemon: kill it, start another, the run is where it was.
            t.kill_daemon()
            t.up()
            head = ok(t, "status", run=run)
            assert head["row"]["seq"] == row["seq"] and head["row"]["next_stage"] == "IMPLEMENT", head
    assert rows[2]["ground_truth"]["state"] == "failed", "TEST-FIRST passes only on a test that fails first"
    assert rows[3]["worker"]["claimed_check_passes"] is True and rows[3]["worker"]["model"] == "fake-write", rows[3]
    assert rows[6]["ground_truth"] == {**rows[6]["ground_truth"], "state": "clean", "exit_code": 0}, rows[6]
    assert rows[7]["review_receipt"] == "sha256:fake-review-1", rows[7]
    assert (rows[8]["next_stage"], rows[8]["pr"]) == ("DONE", 7), rows[8]
    done = ok(t, "status", run=run)["row"]
    assert (done["kind"], done["outcome"]) == ("loop.complete", "done"), done
    assert "SELF-VERIFY" in ok(t, "render", run=run)["text"]

    # Every stage went through the engine and is on the audit record.
    steps = [a for a in t.audit() if a["event"] == "invoke" and a["tool"] == "loop.step"]
    assert len(steps) >= len(STAGES) + 2 and all(a["plugin"] == "loop" for a in steps), len(steps)
    assert any(a["decision"] == "error" for a in steps), "the refused step on the ended run is recorded as an error"


def run(t):
    check(t, "wrong-first")


def red(t):
    # A model that only ever *says* the check passes cannot get a run to done.
    check(t, "always-wrong")
