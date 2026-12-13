"""Shared pieces for the policy-change scenarios: a profile with two rules, and edits to it made
the way an agent (or anyone without the operator's terminal) makes them: by saving the file.

    start(t)               the operator's starting policy: no curl, no wget
    save(t, rules, body)   save the policy file without approving anything
    pending(t)             the change that waits, or None (`rita policy pending --json`)
"""
import json


def rule(word):
    return {"id": f"no-{word}", "tool": "^Bash$", "field": "command", "pattern": f"\\b{word}\\b", "decision": "deny",
            "reason": f"No {word} in this profile.", "fix": "Ask the operator."}


CURL, WGET, SCP = rule("curl"), rule("wget"), rule("scp")


def denies(t, word):
    """True when the profile rule for `word` denies; False when the call is allowed."""
    out = t.bash(f"{word} example.com/x")
    assert out["decision"] in ("allow", "deny"), out
    assert out["decision"] == "allow" or out["rule"] == f"no-{word}", out
    return out["decision"] == "deny"


def start(t):
    t.profile(policy={"net.json": [CURL, WGET]})
    assert denies(t, "curl") and denies(t, "wget") and not denies(t, "scp")
    assert pending(t) is None


def save(t, rules, body=""):
    t.profile(body, policy={"net.json": rules}, approve=False)


def pending(t):
    code, out = t.rita("policy", "pending", "--json")
    assert code == 0, out
    return json.loads(out)


def decisions(t):
    return [r["decision"] for r in t.audit() if r["event"] == "policy"]
