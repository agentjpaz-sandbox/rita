"""A run whose model process dies is recorded as crashed, with the reason, and retried with a
doubling backoff: it never loops hot, and `status` counts the consecutive failures."""
import time

from agent_runs import FIX, finished, script, start, status, wait_for

MODES = ("minimal",)


def check(t, crash):
    model = {"crash_after_turns": 1} if crash else {}
    s = script(t, "crashy", [{"tool": "signals:read"}, {"tool": "signals:triage"}], **model)
    start(t, "on-call", "--every", "1s", "--backoff", "1s", "--script", s, "--input", f"signals={FIX / 'signals-error-spike.json'}")
    wait_for("three runs", lambda: len(finished(t, "on-call")) >= 3, seconds=20)
    done = finished(t, "on-call")
    assert all(r["outcome"] == "crashed" for r in done), [r["outcome"] for r in done]
    assert "exited (Some(3))" in done[0]["reason"], done[0]
    starts = [r["started_ms"] for r in done]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert gaps[0] >= 900 and gaps[1] >= 1.8 * gaps[0] * 0.9, f"the backoff does not grow: {gaps}"
    assert status(t, "on-call")["failures"] >= 3
    time.sleep(2)
    assert len(finished(t, "on-call")) <= 5, "a crashing agent loops hot"


def run(t):
    check(t, crash=True)


def red(t):
    # Seeded failure: a model that does not crash completes its runs.
    check(t, crash=False)
