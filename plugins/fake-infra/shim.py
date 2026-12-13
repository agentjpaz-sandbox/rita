"""Wire shim: the only file that knows rita's wire protocol v1 (proto/README.md).

One JSON object per line on stdin and stdout. Handles `invoke` requests:
    {"v":1,"id":"i1","invoke":"plan","args":{...}}  ->  {"id":"i1","result":{...}}
                                                     or  {"id":"i1","error":{"code":...,"message":...}}
Event requests get the no-opinion reply. Targets come from the file named by RITA_INFRA_TARGETS
(tests, standalone use) or from the core by the `config.get` api callback (key "targets").
Source of truth: plugins/fake-infra/shim.py; the copies in k3s and fly stay byte-identical.
"""
import json
import os
import sys

import infra_contract as contract

PROTOCOL = 1


class ApiError(Exception):
    pass


def _api_over(stdin, stdout):
    counter = [0]

    def api(verb, args):
        counter[0] += 1
        call_id = f"a{counter[0]}"
        stdout.write(json.dumps({"api": verb, "id": call_id, "args": args}) + "\n")
        stdout.flush()
        try:
            reply = json.loads(stdin.readline() or "{}")
        except ValueError:
            reply = {}
        if reply.get("api_reply") != call_id or not reply.get("ok"):
            err = reply.get("error") or {}
            raise ApiError(f"{verb}: {err.get('code', 'no_reply')}: {err.get('message', '')}")
        return reply.get("value")

    return api


def load_targets(api):
    path = os.environ.get("RITA_INFRA_TARGETS")
    if path:
        with open(path) as f:
            doc = json.load(f)
        return doc.get("targets", doc)
    if api is None:
        return {}
    try:
        value = api("config.get", {"key": "targets"})
    except ApiError:
        return {}
    return value if isinstance(value, dict) else {}


def handle(provider, msg, api=None):
    """One request object in, one reply object out."""
    out = {}
    try:
        if not isinstance(msg, dict):
            out = {"error": {"code": "bad_request", "message": "not an object"}}
        elif msg.get("v") != PROTOCOL:
            out = {"error": {"code": "unsupported_version", "message": f"this plugin speaks protocol {PROTOCOL}"}}
        elif "invoke" in msg:
            provider.api = api
            args = msg.get("args") if msg.get("args") is not None else {}
            out = {"result": contract.dispatch(provider, msg["invoke"], args, load_targets(api))}
        # any event: no opinion
    except contract.ContractError as e:
        out = {"error": {"code": e.code, "message": e.message}}
    except Exception as e:  # a provider bug is an error reply, never a silent pass
        print(f"{provider.name}: {type(e).__name__}: {e}", file=sys.stderr)
        out = {"error": {"code": "handler_error", "message": f"{type(e).__name__}: {e}"}}
    if isinstance(msg, dict) and "id" in msg:
        out["id"] = msg["id"]
    return out


def run(provider, stdin=None, stdout=None, argv=None):
    """Serve stdin until it closes. With arguments, run one action: main.py <action> '<json args>'."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        args = json.loads(argv[1]) if len(argv) > 1 else {}
        reply = handle(provider, {"v": PROTOCOL, "invoke": argv[0], "args": args})
        stdout.write(json.dumps(reply, indent=2) + "\n")
        return 0 if "result" in reply and reply["result"]["state"] != "errored" else 1
    while True:
        line = stdin.readline()
        if not line:
            return 0
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError as e:
            stdout.write(json.dumps({"error": {"code": "bad_request", "message": str(e)}}) + "\n")
            stdout.flush()
            continue
        stdout.write(json.dumps(handle(provider, msg, _api_over(stdin, stdout))) + "\n")
        stdout.flush()
