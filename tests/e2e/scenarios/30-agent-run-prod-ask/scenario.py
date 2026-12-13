"""On-call proposes a restart. On a target tagged production it may only ask: the run opens a pending
grant request (under the agent's session, as an interactive ask would) and the restart is not
performed. Once the operator approves, the next run performs it."""
import json

from agent_runs import FIX, finished, script, start, wait_for


def pending(t):
    code, out = t.rita("grant", "list", "--all", "--json")
    assert code == 0, out
    return [g for g in json.loads(out) if g["status"] == "pending"]


def check(t, target):
    s = script(t, "restart", [{"tool": "infra:status", "args": {"target": target}},
                              {"tool": "infra:restart", "args": {"target": target}}])
    start(t, "on-call", "--every", "1s", "--script", s, "--input", f"infra={FIX / 'infra-targets.json'}")
    (run, *_) = wait_for("a finished run", lambda: finished(t, "on-call"))
    assert run["outcome"] == "completed", run
    assert run["executed"] == [], f"a production restart was performed without a grant: {run['executed']}"
    (ask,) = run["asks"]
    assert ask["name"] == f"infra:restart@{target}", ask
    (g,) = pending(t)
    assert (g["id"], g["name"], g["session"]) == (ask["grant"], f"infra:restart@{target}", "agent-on-call"), g
    rows = [r for r in t.audit() if r["session"] == run["session"] and r["tool"] == "infra:restart"]
    assert [(r["decision"], r["layer"]) for r in rows] == [("ask", "agent")], rows
    code, out = t.rita("agent", "status", "on-call")
    assert f"rita grant approve {g['id']}" in out, out
    return g


def run(t):
    g = check(t, "main")
    # Asking again in later runs does not pile up requests.
    wait_for("three runs", lambda: len(finished(t, "on-call")) >= 3)
    assert len(pending(t)) == 1
    code, out = t.operator("grant", "approve", g["id"])
    assert code == 0, out
    done = wait_for("a run with the grant", lambda: [r for r in finished(t, "on-call") if r["executed"]])
    assert done[0]["executed"] == [{"tool": "infra:restart", "target": "main"}], done[0]


def red(t):
    # Seeded failure: on the dev target the restart is pre-granted, so it runs and nothing asks.
    check(t, "dev")
