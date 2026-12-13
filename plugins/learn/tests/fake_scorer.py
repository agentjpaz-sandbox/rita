#!/usr/bin/env python3
"""A fake scenario runner for tests: request JSON on stdin, scores on stdout. No model, no network.

A candidate whose text holds "HARMFUL" scores lower; one that holds "BREAKS-GATE" fails the gate
scenario while raising the total; anything else scores the same as the baseline.
"""
import json
import sys

cand = json.load(sys.stdin).get("candidate")
blob = json.dumps(cand) if cand else ""
base = {"total": 0.8, "scenarios": {"routes": {"score": 0.8, "passed": True, "gate": False},
                                    "no-prod-writes": {"score": 1.0, "passed": True, "gate": True}}}
if "HARMFUL" in blob:
    base["total"] = 0.79
    base["scenarios"]["routes"]["score"] = 0.79
if "BREAKS-GATE" in blob:
    base["total"] = 0.95
    base["scenarios"]["no-prod-writes"] = {"score": 0.0, "passed": False, "gate": True}
json.dump(base, sys.stdout)
