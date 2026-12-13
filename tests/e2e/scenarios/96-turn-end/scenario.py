"""The end of a turn: Claude Code's `Stop` hook runs `rita hook turn_end`. It never blocks (no
output), writes one `turn_end` audit row, and settles what the turn left open: a call Claude Code
asked the person about (approval mode `chat`) that did not run by the end of the turn was not
allowed, so its grant is recorded denied via chat at once, not at the next prompt. A call that ran
stays approved. The session's summary counts its turns. With the daemon down the hook client does
the same in its own process. Seeded red: a hook that is not the end of the turn (`SubagentStop`)
settles nothing."""
import json

RULE = {"id": "no-deploy", "tool": "^Bash$", "field": "command", "pattern": "\\bdeploy\\.sh\\b", "decision": "deny",
        "grant": "deploy", "reason": "A deploy changes what users see."}
CALL = {"tool_name": "Bash", "tool_input": {"command": "./deploy.sh staging"}}


def pending(t):
    return [g for g in t.grants() if g["status"] == "pending"]


def check(t, stop):
    chat = dict(t.env, CLAUDE_CODE_ENTRYPOINT="cli")
    t.profile("", policy={"deploy.json": [RULE]})
    assert t.operator("approvals", "set", "default", "chat", "token")[0] == 0

    # 1. Claude Code asks the person; they say no; Claude answers and the turn ends.
    ask = t.hook("pre_tool", CALL, env=chat)
    assert ask["hookSpecificOutput"]["permissionDecision"] == "ask", ask
    (g,) = pending(t)
    assert t.hook(stop, {"stop_hook_active": False}, env=chat) == {}, "the end of a turn is never blocked"
    after = next(x for x in t.grants() if x["id"] == g["id"])
    assert (after["status"], after["decided_by"]) == ("denied", "chat"), after
    denied = [r for r in t.audit() if r["decision"] == "grant_denied" and r["grant"] == "deploy"]
    assert "the turn ended" in json.loads(denied[-1]["detail"])["inferred"], denied
    ends = [r for r in t.audit() if r["event"] == "turn_end"]
    assert len(ends) == 1 and json.loads(ends[0]["detail"]) == {"settled": 1} and ends[0]["session"] == t.session, ends

    # 2. Next turn: the person allows, the call runs; the end of the turn takes nothing back.
    t.hook("prompt", {"prompt": "deploy after all"}, env=chat)
    t.hook("pre_tool", CALL, env=chat)
    (g,) = pending(t)
    t.hook("post_tool", dict(CALL, tool_response={"exit_code": 0}), env=chat)
    t.hook(stop, {"stop_hook_active": False}, env=chat)
    after = next(x for x in t.grants() if x["id"] == g["id"])
    assert after["decided_by"] in ("chat", "chat:once") and after["status"] != "denied", after
    assert json.loads([r for r in t.audit() if r["event"] == "turn_end"][-1]["detail"]) == {"settled": 0}

    # 3. The daemon down: the hook client settles the turn in its own process.
    t.kill_daemon()
    t.hook("pre_tool", CALL, env=chat)
    (g,) = pending(t)
    t.hook(stop, {"stop_hook_active": False}, env=chat)
    assert next(x for x in t.grants() if x["id"] == g["id"])["status"] == "denied"

    # 4. The session's summary counts its turns.
    t.up()
    t.hook("session_end", {"reason": "exit"}, env=chat)
    (end,) = [r for r in t.audit() if r["decision"] == "session_ended" and r["session"] == t.session]
    assert json.loads(end["detail"])["turns"] == 3, end


def run(t):
    check(t, "turn_end")


def red(t):
    check(t, "SubagentStop")
