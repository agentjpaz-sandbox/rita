"""The delegate plugin through the real binary and daemon: its command guard is seen denying, a
brief it will not run is refused before anything starts and the refusal is a stored result that
outlives the daemon, and a caller cannot raise its own limits. No external CLI is started and no
sandbox is run here; a full delegated run is covered only by the plugin's unit tests with fakes."""
import json

PROFILE = '[plugins]\nenable = ["delegate"]\n[switches]\ndelegate = "enforce"\n'


def invoke(t, action, **args):
    code, out = t.rita("plugin", "invoke", "delegate", action, "--args", json.dumps(args))
    return code, json.loads(out[out.index("{"):])


def check(t, enabled):
    t.profile(PROFILE if enabled else "")
    code, reply = invoke(t, "guard", command="git push origin main")
    assert code == 0 and reply["result"] == {"decision": "deny", "reason": "git push is forbidden"}, reply
    assert invoke(t, "guard", command="git status")[1]["result"] == {"decision": "none"}

    brief = {"task": "Add a clamp", "repo": str(t.workspace), "base": "HEAD", "model": "fast", "session": "e2e",
             "network": True}  # not a field a brief has: a typo must not silently drop a restriction
    code, reply = invoke(t, "run", brief=brief)
    result = reply["result"]
    assert code == 0 and result["status"] == "refused" and result["invocations"] == 0, reply
    assert "unknown brief fields: network" in result["reason"], result
    t.kill_daemon()
    t.up()
    stored = invoke(t, "status", run_id=result["run_id"])[1]["result"]
    assert (stored["status"], stored["reason"]) == ("refused", result["reason"]), stored

    code, reply = invoke(t, "run", brief=brief, operator_limit={"default": 9})
    assert code == 1 and "does not take 'operator_limit'" in reply["error"]["message"], reply
    code, reply = invoke(t, "status", run_id="../../etc")
    assert code == 1, reply

    tools = [a["tool"] for a in t.audit() if a["event"] == "invoke" and a["plugin"] == "delegate"]
    assert tools.count("delegate.guard") == 2 and tools.count("delegate.run") == 2, tools


def run(t):
    check(t, True)


def red(t):
    check(t, False)
