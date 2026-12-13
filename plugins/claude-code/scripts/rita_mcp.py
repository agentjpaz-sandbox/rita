#!/usr/bin/env python3
"""rita's MCP server for Claude Code: rita's state as read-only tools the agent can call.

    status   profile, plugins and switches, daemon, pending grants, today's spend, recent denies
    grants   pending grant requests and recent denies, and who may approve them
    spend    today's metered spend against the profile's daily budget
    audit    recent audit rows, filtered by session and decision (inputs are hashes, as stored)

Every tool reads; none writes. The only commands it runs are `rita status --json` and
`rita audit --json` with arguments it checked itself, never through a shell. It never runs
`rita grant`, never reads the operator token and has no tool that approves, denies, revokes,
changes a profile, a switch or a dial: there is no loosening path here, by construction, and a
test fails if one appears. Each call still reaches rita's own PreToolUse hook as an `mcp__...`
tool call, so it is decided and audited like any other.

Transport: MCP over stdio, one JSON-RPC message per line. Standard library only. `RITA_BIN`
names the binary (default: `rita` on PATH).
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rita_cc  # noqa: E402  (run_rita, snapshot, APPROVE)

VERSION = "0.1.0"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
DECISIONS = ("allow", "deny", "ask", "granted", "error", "shadow_deny", "grant_approved", "grant_denied",
             "grant_revoked", "session_ended")
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

TOOLS = [
    {"name": "status", "title": "rita status",
     "description": "rita's read-only snapshot: active profile and its chain, plugins and switches, whether the "
                    "daemon is up, pending grants, today's metered spend against the budget, and recent denies.",
     "inputSchema": {"type": "object", "properties": {
         "denies": {"type": "integer", "minimum": 0, "maximum": 50, "description": "How many recent denies (default 5)"}},
         "additionalProperties": False}},
    {"name": "grants", "title": "rita pending grants",
     "description": "Grant requests waiting for the operator, and recent denies. Read-only: only the operator "
                    "approves, in their own terminal or the console. Tell them which grant the work waits on and why.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "spend", "title": "rita spend today",
     "description": "Today's metered model spend (UTC day) against the profile's budget_usd_per_day dial.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "audit", "title": "rita audit query",
     "description": "The most recent audit rows, newest last, optionally for one session and one decision. "
                    "Inputs appear as hashes, as rita stores them.",
     "inputSchema": {"type": "object", "properties": {
         "session": {"type": "string", "description": "Only this session id"},
         "decision": {"type": "string", "enum": list(DECISIONS), "description": "Only rows with this decision"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "How many rows (default 20)"}},
         "additionalProperties": False}},
]
for _tool in TOOLS:
    _tool["annotations"] = dict(READ_ONLY, title=_tool["title"])


class BadArgs(ValueError):
    pass


def _int(args, key, default, low, high):
    v = args.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
        raise BadArgs(f"`{key}` must be a whole number from {low} to {high}.")
    return v


def _only(args, allowed):
    extra = sorted(set(args) - set(allowed))
    if extra:
        raise BadArgs(f"unknown argument(s) {extra}; this tool takes {sorted(allowed) or 'none'}.")


def _snapshot(denies=5):
    code, out, err = rita_cc.run_rita("status", "--json", "--denies", str(denies))
    if code != 0:
        raise RuntimeError((err or out).strip() or f"rita status exited {code}")
    return json.loads(out)


def tool_status(args):
    _only(args, ["denies"])
    return _snapshot(_int(args, "denies", 5, 0, 50))


def tool_grants(args):
    _only(args, [])
    s = _snapshot()
    return {"pending": (s.get("grants") or {}).get("pending", []), "active": (s.get("grants") or {}).get("active", 0),
            "recent_denies": s.get("denies") or [], "how_to_approve": rita_cc.APPROVE,
            "console": (s.get("approve") or {}).get("console")}


def tool_spend(args):
    _only(args, [])
    spend = _snapshot().get("spend") or {}
    budget, today = spend.get("budget_usd_per_day"), spend.get("today_usd")
    left = None if budget is None or today is None else round(max(budget - today, 0.0), 6)
    return {"today_usd": today, "budget_usd_per_day": budget, "left_usd": left, "day": "UTC"}


def tool_audit(args):
    _only(args, ["session", "decision", "limit"])
    argv = ["audit", "--json", "-n", str(_int(args, "limit", 20, 1, 200))]
    if "session" in args:
        if not isinstance(args["session"], str) or not SESSION.match(args["session"]):
            raise BadArgs("`session` must be a session id: letters, digits, `.`, `_`, `:` or `-`, at most 128.")
        argv += ["--session", args["session"]]
    if "decision" in args:
        if args["decision"] not in DECISIONS:
            raise BadArgs(f"`decision` must be one of {list(DECISIONS)}.")
        argv += ["--decision", args["decision"]]
    code, out, err = rita_cc.run_rita(*argv)
    if code != 0:
        raise RuntimeError((err or out).strip() or f"rita audit exited {code}")
    return {"rows": [json.loads(line) for line in out.splitlines() if line.startswith("{")]}


HANDLERS = {"status": tool_status, "grants": tool_grants, "spend": tool_spend, "audit": tool_audit}


def call_tool(name, args):
    handler = HANDLERS.get(name)
    if handler is None:
        return {"isError": True, "content": [{"type": "text", "text":
                f"No tool {name!r}. rita's MCP tools are read-only: {', '.join(HANDLERS)}. Approving a grant is the "
                "operator's, in their own terminal (`rita grant approve <id>`)."}]}
    try:
        result = handler(args if isinstance(args, dict) else {})
    except BadArgs as e:
        return {"isError": True, "content": [{"type": "text", "text": f"{name}: {e}"}]}
    except (RuntimeError, ValueError) as e:
        return {"isError": True, "content": [{"type": "text", "text":
                f"{name}: rita is not available ({e}). Fix: put `rita` on PATH (`make build`), or start it with `rita up`."}]}
    return {"content": [{"type": "text", "text": json.dumps(result, indent=1, sort_keys=True)}], "structuredContent": result}


def handle(msg):
    """One JSON-RPC message in, the reply out (None for a notification)."""
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "rita", "version": VERSION},
                  "instructions": "Read-only view of rita: status, pending grants, spend and the audit record. "
                                  "Nothing here approves or changes anything; the operator decides grants."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = call_tool(params.get("name"), params.get("arguments") or {})
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method {method!r} is not supported"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}}
        else:
            reply = handle(msg) if isinstance(msg, dict) else {
                "jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batches are not supported"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
