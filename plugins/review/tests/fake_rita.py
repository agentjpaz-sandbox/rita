#!/usr/bin/env python3
"""Stands in for `rita plugin invoke review run` in the loop and gate cargo tests: the review plugin's own
`run` action with its fake model, signed with the published test key (RFC 8032 TEST 3), answered
the way `rita plugin invoke` prints it. Usage: fake_rita.py <review plugin dir> <mode> <log> plugin invoke ...

Modes: `ok`; `tamper` (a blocking verdict rewritten to clean after signing); `fail` (the invoke is
refused, as when the plugin is not enabled)."""
import json
import os
import sys

plugin_dir, mode, log = sys.argv[1:4]
argv = sys.argv[4:]
assert argv[:2] == ["plugin", "invoke"] and argv[3] == "run", argv
args = json.loads(argv[argv.index("--args") + 1])
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"plugin": argv[2], "session": argv[argv.index("--session") + 1], "args": args}) + "\n")
if mode == "fail":
    print(json.dumps({"ok": False, "error": {"code": "unknown_plugin", "message": f"no enabled plugin {argv[2]}"}}, indent=2))
    sys.exit(1)
sys.path.insert(0, plugin_dir)
from rita_review import actions  # noqa: E402

result = actions.run(args, {"model": "fake", "signing_key_path": os.path.join(plugin_dir, "tests/fixtures/test-key.pem")})
if mode == "tamper" and result["receipt"]:
    result["receipt"]["body"]["verdict"] = "clean"
    result["receipt"]["body"]["findings"]["counts"]["blocking"] = 0
print(json.dumps({"ok": True, "result": result, "audit_seq": 1}, indent=2))
