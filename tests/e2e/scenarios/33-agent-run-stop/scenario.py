"""`rita agent stop` ends an agent: no further runs, and a run in flight is ended and recorded as
stopped. Starting it again starts a fresh schedule; run numbers keep counting."""
import time

from agent_runs import FIX, finished, runs, script, start, status, wait_for

MODES = ("minimal",)


def check(t, stop):
    start(t, "on-call", "--every", "1s", "--input", f"signals={FIX / 'signals-error-spike.json'}",
          "--input", f"infra={FIX / 'infra-targets.json'}")
    wait_for("two runs", lambda: len(finished(t, "on-call")) >= 2)
    if stop:
        code, out = t.rita("agent", "stop", "on-call")
        assert code == 0, out
    time.sleep(0.5)
    before = len(runs(t, "on-call"))
    time.sleep(2.5)
    after = runs(t, "on-call")
    assert len(after) == before, f"{len(after) - before} runs after stop"
    assert status(t, "on-call")["state"] == "stopped"


def run(t):
    check(t, stop=True)
    # A run in flight is ended, not left behind: a model that hangs is stopped and recorded.
    slow = script(t, "slow", [{"tool": "signals:read"}], usd_per_turn=0.01)
    hang = t.workspace / "hang.py"
    hang.write_text("import sys, time\nsys.stdin.readline()\ntime.sleep(60)\n")
    start(t, "on-call", "--every", "1s", "--command", "python3", str(hang))
    wait_for("a run in flight", lambda: status(t, "on-call")["state"] == "running")
    assert t.rita("agent", "stop", "on-call")[0] == 0
    last = wait_for("the stopped run", lambda: [r for r in finished(t, "on-call") if r["outcome"] == "stopped"])
    assert last[0]["backend"] == "command" and slow.exists(), last[0]
    seqs = [r["seq"] for r in runs(t, "on-call")]
    assert seqs == sorted(set(seqs)), f"run numbers repeat: {seqs}"


def red(t):
    # Seeded failure: without stop, the interval keeps firing.
    check(t, stop=False)
