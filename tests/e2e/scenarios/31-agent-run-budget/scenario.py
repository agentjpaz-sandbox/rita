"""A run stops when the next model turn would pass the definition's budget (on-call: $0.50 a run):
the run ends `budget_exhausted`, nothing after the stop runs, and the spend is on the meter."""
from agent_runs import FIX, finished, script, start, status, wait_for

MODES = ("minimal",)


def check(t, usd_per_turn):
    steps = [{"tool": "signals:read"}, {"tool": "signals:triage"}] + [{"tool": "infra:status", "args": {"target": "main"}}] * 4
    s = script(t, "spendy", steps, usd_per_turn=usd_per_turn)
    start(t, "on-call", "--every", "1s", "--script", s, "--input", f"signals={FIX / 'signals-error-spike.json'}",
          "--input", f"infra={FIX / 'infra-targets.json'}")
    (run, *_) = wait_for("a finished run", lambda: finished(t, "on-call"))
    assert run["outcome"] == "budget_exhausted", run
    assert "0.50 per run" in run["reason"], run
    assert run["usd"] <= 0.5 and run["turns"] == 2 and len(run["tools"]) == 2, run
    st = wait_for("the day's spend", lambda: (s := status(t, "on-call"))["spent_today_usd"] and s)
    assert st["spent_today_usd"] >= run["usd"] > 0, st
    rows = [r for r in t.audit() if r["session"] == run["session"] and r["event"] == "pre_tool"]
    assert len(rows) == 2, "no tool call after the stop"


def run(t):
    check(t, 0.2)


def red(t):
    # Seeded failure: cheap turns fit the budget, so the run completes.
    check(t, 0.01)
