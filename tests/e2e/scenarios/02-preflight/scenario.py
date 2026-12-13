"""Preflight at session start: a production credential in the agent's environment fails the
session, and a failed session cannot use tools. A clean session is untouched."""
from harness import context_of, decision_of

PROFILE = '[preflight]\nforbid_env = ["PROD_DEPLOY_KEY"]\n'


def check(t, profile):
    t.profile(profile)
    dirty = dict(t.env, PROD_DEPLOY_KEY="not-a-real-key")
    start = t.hook("session_start", {"source": "startup"}, session="dirty", env=dirty)
    assert "preflight failed" in context_of(start) and "PROD_DEPLOY_KEY" in context_of(start), start
    assert "not-a-real-key" not in str(start), "preflight must name the variable, never show its value"
    out = t.raw("pre_tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}}, session="dirty", env=dirty)
    assert (out["decision"], out["rule"], out["layer"]) == ("deny", "preflight-failed", "core"), out
    assert "start a new session" in out["reason"], out

    clean = t.hook("session_start", {"source": "startup"}, session="clean")
    assert "preflight" not in context_of(clean), clean
    assert decision_of(t.hook("pre_tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}}, session="clean")) == "allow"


def run(t):
    check(t, PROFILE)


def red(t):
    check(t, "")  # nothing is forbidden, so the dirty session is not caught
