"""A started on-call agent runs on its interval under the daemon's supervisor: each run is a rita
session, its tool calls go through the engine (policy and audit) and its spend is metered; the
finding it makes from the signals file is stored and shown by `rita agent runs` and `status`."""
import json

from agent_runs import FIX, finished, start, status, wait_for, write_json

DENY_LOGS = {"id": "no-infra-logs", "tool": "^infra:logs$", "field": "target", "pattern": ".", "decision": "deny",
             "reason": "Logs may hold user data."}


def check(t, signals):
    # The profile's policy applies to a headless run exactly as to an interactive one.
    t.profile(policy={"agents.json": [DENY_LOGS]})
    start(t, "on-call", "--every", "1s", "--input", f"signals={signals}", "--input", f"infra={FIX / 'infra-targets.json'}")
    (run, *_) = wait_for("a finished run", lambda: finished(t, "on-call"))
    assert run["outcome"] == "completed", run
    assert run["session"] == "agent-on-call-1" and run["usd"] > 0 and run["turns"] >= 3, run
    worst = run["findings"][0]
    assert (worst["service"], worst["target"], worst["severity"]) == ("checkout", "main", "critical"), run["findings"]
    assert worst["evidence"] == ["sig-2", "sig-3"], worst

    code, out = t.rita("agent", "runs", "on-call", "-n", "1")
    assert code == 0 and "finding: checkout on main (critical)" in out, out
    st = status(t, "on-call")
    assert st["last_run"]["findings"] and st["backend"] == "fake", st

    rows = [r for r in t.audit() if r["session"] == "agent-on-call-1"]
    assert {"session_start", "pre_tool"} <= {r["event"] for r in rows}, rows
    assert any(r["tool"] == "signals:read" and r["decision"] == "allow" for r in rows), rows


def run(t):
    check(t, FIX / "signals-error-spike.json")
    # A tool the profile denies is denied to the agent, by the profile's rule, on the record.
    from agent_runs import script
    s = script(t, "logs", [{"tool": "infra:logs", "args": {"target": "main"}}])
    t.rita("agent", "stop", "on-call")
    start(t, "on-call", "--every", "1s", "--script", s, "--input", f"infra={FIX / 'infra-targets.json'}")
    last = wait_for("a run of the second script", lambda: [r for r in finished(t, "on-call") if r["tools"] and r["tools"][0]["tool"] == "infra:logs"])
    assert last[0]["denied"] and "no-infra-logs" in last[0]["denied"][0]["reason"], last[0]
    assert any(r["rule"] == "no-infra-logs" and r["decision"] == "deny" for r in t.audit()), "the denial is audited"


def red(t):
    # Seeded failure: the signals file holds nothing, so there is nothing to find.
    check(t, write_json(t, "empty-signals.json", {"v": 1, "kind": "signals", "source": "synthetic", "items": []}))
