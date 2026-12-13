"""The schedule outlives the daemon: after the daemon is killed (SIGKILL, no shutdown path) and
started again, the started agent resumes its runs, numbering continues, and nothing ran while it
was down."""
import time

from agent_runs import FIX, finished, runs, start, wait_for

MODES = ("minimal",)


def check(t, restart):
    start(t, "on-call", "--every", "1s", "--input", f"signals={FIX / 'signals-error-spike.json'}",
          "--input", f"infra={FIX / 'infra-targets.json'}")
    wait_for("a run", lambda: finished(t, "on-call"))
    t.kill_daemon()
    seen = len(runs(t, "on-call"))
    time.sleep(1.5)
    assert len(runs(t, "on-call")) == seen, "nothing runs while the daemon is down"
    if restart:
        t.up()
    wait_for("a run after the restart", lambda: len(finished(t, "on-call")) > seen, seconds=8)
    seqs = [r["seq"] for r in runs(t, "on-call")]
    assert seqs == list(range(1, len(seqs) + 1)), seqs
    outcomes = {r["outcome"] for r in runs(t, "on-call")}
    assert outcomes <= {"completed", "interrupted", "running"}, outcomes


def run(t):
    check(t, restart=True)


def red(t):
    # Seeded failure: the daemon is not brought back, so the schedule does not resume.
    check(t, restart=False)
