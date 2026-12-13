"""The improvement advisor, started on its weekly schedule, runs when a `feedback.received` event
arrives (`rita agent emit`): it reads the export through the masker, ranks it, and stores ranked
proposals with their evidence. No raw e-mail address, phone number or user id reaches the record."""
import json

from agent_runs import FIX, finished, start, status, wait_for

MODES = ("minimal",)


def check(t, feedback):
    start(t, "improvement-advisor")
    # The supervisor picks the agent up on its next tick: next Monday 06:17 UTC, not now.
    st = wait_for("the weekly schedule", lambda: (s := status(t, "improvement-advisor"))["next_due_ms"] and s)
    assert st["state"] == "waiting" and st["runs"] == 0, st
    code, out = t.rita("agent", "emit", "feedback.received", "--payload", json.dumps({"feedback": str(feedback)}))
    assert code == 0 and "queued for improvement-advisor" in out, out
    (run, *_) = wait_for("a finished run", lambda: finished(t, "improvement-advisor"))
    assert run["trigger"]["event"] == "feedback.received", run
    themes = [(p["rank"], p["theme"]) for p in run["proposals"]]
    assert themes == [(1, "checkout"), (2, "search"), (3, "dashboard"), (4, "page:/cart")], run
    assert all(p["evidence"] for p in run["proposals"]), run["proposals"]
    record = json.dumps(run)
    for raw in ("pat@example.com", "555 010 0199", "u-1001"):
        assert raw not in record, f"{raw} reached the run record"
    code, out = t.rita("agent", "runs", "improvement-advisor")
    assert "proposal #1: checkout" in out, out


def run(t):
    check(t, FIX / "feedback-neutral.json")


def red(t):
    # Seeded failure: a malformed export yields no proposals.
    check(t, FIX / "feedback-malformed.json")
