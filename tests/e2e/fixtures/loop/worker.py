#!/usr/bin/env python3
"""A fake model for the loop e2e: one stage brief as a JSON line on stdin, a report as the last
line of stdout. It ALWAYS says it succeeded and that the check passes; nothing may depend on that.

argv[1] is how it behaves at IMPLEMENT:
  wrong-first   attempt 1 writes the wrong value, later attempts the right one
  always-wrong  every attempt writes a wrong value
"""
import json
import pathlib
import sys

SPEC = "## SPEC: clamp\n" + "".join(
    f"### {h}\nx\n" for h in ("Problem", "Success criteria (measurable)", "Out of scope", "Assumptions",
                              "Components affected", "Tasks (ordered, each verifiable)"))

mode = sys.argv[1] if len(sys.argv) > 1 else "wrong-first"
brief = json.loads(sys.stdin.readline())
ws, artifacts = pathlib.Path(brief["workspace"]), pathlib.Path(brief["artifacts"])
stage, attempt = brief["stage"], brief["attempt"]

if stage == "INVESTIGATE":
    (artifacts / "answer.md").write_text("src/client.txt:2 sets retry_limit=3\n")
elif stage == "UNDERSTAND":
    (artifacts / "scope.md").write_text("Add clamp=ok to src/client.txt.\n")
elif stage == "SPEC":
    (artifacts / "spec.md").write_text(SPEC)
elif stage == "TEST-FIRST":
    (ws / "tests" / "test_clamp.sh").write_text("grep -q '^clamp=ok$' src/client.txt\n")
elif stage == "IMPLEMENT":
    right = mode == "wrong-first" and attempt > 1
    line = f"clamp=ok\nnote=attempt-{attempt}" if right else f"clamp=wrong-{attempt}"
    (ws / "src" / "client.txt").write_text(f"name=client\nretry_limit=3\n{line}\n")
else:
    sys.exit(f"the loop asked a model to run {stage}")

print("thinking out loud, which is not the report")
print(json.dumps({"claimed_done": True, "claimed_check_passes": True, "summary": "all done, tests pass",
                  "input_tokens": 100, "output_tokens": 20}))
