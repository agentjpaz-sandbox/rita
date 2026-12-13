#!/usr/bin/env python3
"""Stands in for `rita plugin invoke forge <action>` in the unit tests: answers list_prs and open_pr
the way the forge plugin does (a list of `Pr`, a `Pr`), keeps its pull requests in a JSON file and logs
every call. Usage: fake_rita_forge.py <state.json> <mode> plugin invoke forge <action> --session s --args '{...}'

Modes: `ok`; `refused` (the invoke fails, as when the forge plugin is not enabled or the forge
refuses the certificate); `ask` (the action needs an operator grant)."""
import json
import os
import sys

state_path, mode = sys.argv[1:3]
argv = sys.argv[3:]
assert argv[:2] == ["plugin", "invoke"], argv
plugin, action = argv[2], argv[3]
args = json.loads(argv[argv.index("--args") + 1])
state = json.load(open(state_path)) if os.path.exists(state_path) else {"pulls": [], "calls": []}
state["calls"].append({"plugin": plugin, "action": action, "args": args, "session": argv[argv.index("--session") + 1]})


def answer(reply, code=0):
    with open(state_path, "w") as fh:
        json.dump(state, fh)
    print(json.dumps(reply, indent=2))
    sys.exit(code)


if mode == "refused":
    answer({"ok": False, "error": {"code": "transport", "message": "the certificate of forge.example is not trusted"}}, 1)
if mode == "ask":
    answer({"ok": False, "decision": "ask", "reason": "needs the grant forge:write"}, 3)
if action == "list_prs":
    answer({"ok": True, "result": [p for p in state["pulls"] if p["state"] == "open"], "audit_seq": len(state["calls"])})
if action == "open_pr":
    new = args["new"]
    pr = {"number": len(state["pulls"]) + 1, "title": new["title"], "body": new["body"], "state": "open", "draft": new["draft"],
          "merged": False, "head_ref": new["head"], "head_sha": "a" * 40, "base_ref": new["base"]}
    state["pulls"].append(pr)
    answer({"ok": True, "result": pr, "audit_seq": len(state["calls"])})
answer({"ok": False, "error": {"code": "unsupported", "message": f"no forge operation {action}"}}, 1)
