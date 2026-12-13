#!/usr/bin/env python3
"""Seeded red for the conformance suite: a plugin that answers every line with only the id.
`make conformance` checks that the suite FAILS on it, so a suite that cannot fail is caught."""
import json
import sys

for line in sys.stdin:
    try:
        print(json.dumps({"id": json.loads(line).get("id", "")}), flush=True)
    except ValueError:
        print("{}", flush=True)
