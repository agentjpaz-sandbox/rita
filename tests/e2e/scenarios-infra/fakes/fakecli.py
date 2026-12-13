#!/usr/bin/env python3
"""A fake `kubectl` / `fly`. Put a symlink to this file first on PATH under either name.

It records every call and replays canned output. Everything lives beside the bin directory it was
started from (<base>/bin/kubectl -> <base>):
  <base>/calls.jsonl  one line per call: {"bin", "argv", "env" (names only, never values),
                      "kubeconfig_mode", "stdin_sha256", "stdin_bytes"}
  <base>/rules.json   [{"bin"?, "match": <regex over the argv joined by spaces>, "stdout"?, "stderr"?,
                        "exit"?, "times"?}]  first match wins; "times": n retires a rule after n uses.
With no matching rule the call exits 0 with empty output.
"""
import hashlib
import json
import os
import re
import stat
import sys

WATCHED_ENV = ("KUBECONFIG", "FLY_API_TOKEN", "FLY_ACCESS_TOKEN", "HTTPS_PROXY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN")


def main():
    base = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0])))
    name, argv = os.path.basename(sys.argv[0]), sys.argv[1:]
    data = b"" if sys.stdin.isatty() else sys.stdin.buffer.read()
    call = {"bin": name, "argv": argv, "env": sorted(k for k in WATCHED_ENV if k in os.environ),
            "stdin_sha256": hashlib.sha256(data).hexdigest() if data else None, "stdin_bytes": len(data)}
    kubeconfig = os.environ.get("KUBECONFIG")
    if kubeconfig and os.path.exists(kubeconfig):
        call["kubeconfig_mode"] = oct(stat.S_IMODE(os.stat(kubeconfig).st_mode))
    with open(os.path.join(base, "calls.jsonl"), "a") as f:
        f.write(json.dumps(call) + "\n")
    rules_path, used_path = os.path.join(base, "rules.json"), os.path.join(base, "used.json")
    rules = json.load(open(rules_path)) if os.path.exists(rules_path) else []
    used = json.load(open(used_path)) if os.path.exists(used_path) else {}
    line = " ".join(argv)
    for index, rule in enumerate(rules):
        if rule.get("bin", name) != name or not re.search(rule["match"], line):
            continue
        if "times" in rule:
            if used.get(str(index), 0) >= rule["times"]:
                continue
            used[str(index)] = used.get(str(index), 0) + 1
            with open(used_path, "w") as f:
                json.dump(used, f)
        sys.stdout.write(rule.get("stdout", ""))
        sys.stderr.write(rule.get("stderr", ""))
        return int(rule.get("exit", 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
